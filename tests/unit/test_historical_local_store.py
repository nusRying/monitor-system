"""Tests for the historical local store (no network)."""
from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.historical import local_store


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    """Fresh historical DB per test."""
    db_path = tmp_path / "historical.sqlite"
    # Reset the module-level connection cache so a stale connection
    # to the previous tmp_path doesn't leak across tests.
    local_store.close_historical_db()
    local_store._connections.clear()
    local_store.init_historical_db(db_path)
    yield db_path
    local_store.close_historical_db(db_path)
    local_store._connections.clear()


def _iso(d: datetime) -> str:
    return d.replace(tzinfo=timezone.utc).isoformat() if d.tzinfo is None else d.isoformat()


def test_init_creates_schema(isolated_db):
    """Tables exist after init."""
    conn = sqlite3.connect(str(isolated_db))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
        assert {"schema_meta", "dataset_manifest", "ohlcv_bars",
                "corporate_actions", "fundamental_observations"} <= names
        # Schema version recorded
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        assert version[0] == str(local_store.HISTORICAL_SCHEMA_VERSION)
    finally:
        conn.close()


def test_insert_manifest_records_required_fields(isolated_db):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=5,
        payload_rows=[(1, 2, 3), (4, 5, 6)],
    )
    m = local_store.latest_manifest_for(
        asset_kind="stock", asset="NVDA", data_kind="ohlcv"
    )
    assert m is not None
    assert m.id == ds_id
    assert m.provider == "yahoo"
    assert m.observation_count == 5
    assert m.sha256  # 64-char hex
    assert len(m.sha256) == 64
    assert m.actual_start == _iso(start)
    assert m.actual_end == _iso(end)


def test_manifest_is_immutable(isolated_db):
    """Re-inserting a manifest does NOT update the first row; it
    inserts a new row that supersedes the old one."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)
    first_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=2,
        payload_rows=[(1, 2)],
        supersedes_id=None,
    )
    second_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=4,
        payload_rows=[(1, 2), (3, 4), (5, 6), (7, 8)],
        supersedes_id=first_id,
    )
    assert first_id != second_id
    # Both rows still present.
    rows = local_store.get_manifests(
        asset="NVDA", asset_kind="stock", data_kind="ohlcv"
    )
    assert {r.id for r in rows} == {first_id, second_id}
    # The second one's supersedes_id points at the first.
    second = next(r for r in rows if r.id == second_id)
    assert second.supersedes_id == first_id
    # The first one is unchanged.
    first = next(r for r in rows if r.id == first_id)
    assert first.observation_count == 2


def test_ohlcv_insert_and_as_of(isolated_db):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 5, tzinfo=timezone.utc)
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=5,
        payload_rows=[(1, 2, 3, 4, 5, 6, 7)] * 5,
    )
    bars = [
        (datetime(2024, 1, 1, tzinfo=timezone.utc), 100, 105, 99, 104, 1e6, None),
        (datetime(2024, 1, 2, tzinfo=timezone.utc), 104, 110, 103, 108, 1e6, None),
        (datetime(2024, 1, 3, tzinfo=timezone.utc), 108, 109, 107, 108, 1e6, None),
        (datetime(2024, 1, 4, tzinfo=timezone.utc), 108, 112, 108, 111, 1e6, None),
        (datetime(2024, 1, 5, tzinfo=timezone.utc), 111, 115, 110, 113, 1e6, None),
    ]
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind="stock", asset="NVDA", source="yahoo", bars=bars
    )
    # All bars before as_of
    rows = local_store.get_ohlcv_as_of(
        asset_kind="stock", asset="NVDA",
        as_of=datetime(2024, 1, 5, tzinfo=timezone.utc),
    )
    assert len(rows) == 5
    # Truncate at as_of (exclusive of the boundary)
    rows = local_store.get_ohlcv_as_of(
        asset_kind="stock", asset="NVDA",
        as_of=datetime(2024, 1, 3, tzinfo=timezone.utc),
    )
    assert len(rows) == 3
    assert rows[-1][0] == _iso(datetime(2024, 1, 3, tzinfo=timezone.utc))
    # Future as_of returns everything (no future leak by construction)
    rows = local_store.get_ohlcv_as_of(
        asset_kind="stock", asset="NVDA",
        as_of=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert len(rows) == 5


def test_ohlcv_dedup_on_duplicate_timestamp(isolated_db):
    """Insert OR REPLACE: same (asset, ts, source, dataset_id) is overwritten."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 5, tzinfo=timezone.utc)
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=1,
        payload_rows=[(1,)],
    )
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind="stock", asset="NVDA", source="yahoo",
        bars=[(datetime(2024, 1, 2, tzinfo=timezone.utc),
              100, 105, 99, 104, 1e6, None)],
    )
    # Second insert with the same dataset_id/source/asset/ts overwrites
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind="stock", asset="NVDA", source="yahoo",
        bars=[(datetime(2024, 1, 2, tzinfo=timezone.utc),
              200, 205, 199, 204, 2e6, None)],
    )
    rows = local_store.get_ohlcv_as_of(
        asset_kind="stock", asset="NVDA",
        as_of=datetime(2024, 1, 5, tzinfo=timezone.utc),
    )
    assert len(rows) == 1
    assert rows[0][4] == 204.0  # close overwritten


def test_fundamental_insert_and_as_of(isolated_db):
    ds_id = local_store.insert_manifest(
        provider="sec_edgar",
        asset_kind="stock",
        asset="NVDA",
        data_kind="fundamentals",
        requested_start=datetime(2020, 1, 1, tzinfo=timezone.utc),
        requested_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        actual_start=datetime(2020, 2, 14, tzinfo=timezone.utc),
        actual_end=datetime(2024, 11, 22, tzinfo=timezone.utc),
        observation_count=2,
        payload_rows=[(1,), (2,)],
    )
    observations = [
        ("Revenues",
         datetime(2023, 12, 31, tzinfo=timezone.utc),
         datetime(2024, 2, 21, tzinfo=timezone.utc),
         60.9e9, "USD", "duration"),
        ("Revenues",
         datetime(2024, 9, 30, tzinfo=timezone.utc),
         datetime(2024, 11, 20, tzinfo=timezone.utc),
         35.1e9, "USD", "duration"),
    ]
    local_store.insert_fundamental_observations(
        ds_id, asset="NVDA", cik="0001045810",
        source="sec_edgar", observations=observations,
    )
    # As-of filter: a filing published after as_of must not appear.
    rows = local_store.get_fundamentals_as_of(
        asset="NVDA", as_of=datetime(2024, 6, 1, tzinfo=timezone.utc)
    )
    assert len(rows) == 1
    assert rows[0][0] == "Revenues"
    assert rows[0][2] == _iso(datetime(2024, 2, 21, tzinfo=timezone.utc))
    # At end-of-2024 both filings visible.
    rows = local_store.get_fundamentals_as_of(
        asset="NVDA", as_of=datetime(2024, 12, 31, tzinfo=timezone.utc)
    )
    assert len(rows) == 2


def test_corporate_actions_insert(isolated_db):
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="actions",
        requested_start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        requested_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        actual_start=None,
        actual_end=None,
        observation_count=1,
        payload_rows=[(1,)],
    )
    actions = [
        (datetime(2024, 6, 7, tzinfo=timezone.utc), "split", 10.0, None),
        (datetime(2024, 6, 7, tzinfo=timezone.utc), "dividend", None, 0.01),
    ]
    local_store.insert_corporate_actions(
        ds_id, asset_kind="stock", asset="NVDA",
        source="yahoo", actions=actions,
    )
    rows = local_store.get_corporate_actions_as_of(
        asset_kind="stock", asset="NVDA",
        as_of=datetime(2024, 12, 31, tzinfo=timezone.utc),
    )
    assert len(rows) == 2


def test_count_observations(isolated_db):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 5, tzinfo=timezone.utc)
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=5,
        payload_rows=[(1,)] * 5,
    )
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind="stock", asset="NVDA", source="yahoo",
        bars=[
            (datetime(2024, 1, 1, tzinfo=timezone.utc), 1, 2, 1, 1, 1, None),
            (datetime(2024, 1, 2, tzinfo=timezone.utc), 1, 2, 1, 1, 1, None),
            (datetime(2024, 1, 3, tzinfo=timezone.utc), 1, 2, 1, 1, 1, None),
        ],
    )
    assert local_store.count_observations(
        asset_kind="stock", asset="NVDA", data_kind="ohlcv"
    ) == 3


def test_sha256_stable_for_same_payload(isolated_db):
    """Identical payload -> identical sha256; different payload -> different sha."""
    payload = [(1, 2, 3), (4, 5, 6)]
    a = local_store._compute_sha256(payload)
    # Same content again -> same hash.
    c = local_store._compute_sha256([(1, 2, 3), (4, 5, 6)])
    # Different content -> different hash.
    d = local_store._compute_sha256([(1, 2, 3), (4, 5, 7)])
    assert a == c
    assert a != d


def test_restart_recovery_reuses_db(isolated_db, monkeypatch):
    """Closing and reopening the connection preserves state."""
    local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="AAPL",
        data_kind="ohlcv",
        requested_start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        requested_end=datetime(2024, 1, 5, tzinfo=timezone.utc),
        actual_start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        actual_end=datetime(2024, 1, 5, tzinfo=timezone.utc),
        observation_count=0,
        payload_rows=[],
    )
    local_store.close_historical_db(isolated_db)
    local_store._connections.clear()
    # Reopen
    local_store.init_historical_db(isolated_db)
    rows = local_store.get_manifests(asset="AAPL", asset_kind="stock")
    assert len(rows) == 1
    assert rows[0].asset == "AAPL"
