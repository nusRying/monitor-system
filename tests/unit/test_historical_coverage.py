"""Tests for the historical coverage report (no network)."""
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


def _seed_ohlcv(
    asset_kind: str,
    asset: str,
    *,
    start: datetime,
    end: datetime,
    freq_days: int = 1,
    source: str = "yahoo",
    adj_close: float = None,
):
    ds_id = local_store.insert_manifest(
        provider=source,
        asset_kind=asset_kind,
        asset=asset,
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=0,
        payload_rows=[],
    )
    bars = []
    cur = start
    n = 0
    while cur <= end:
        bars.append((cur, 100.0, 105.0, 95.0, 102.0, 1e6, adj_close))
        cur = cur + timedelta(days=freq_days)
        n += 1
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind=asset_kind, asset=asset, source=source, bars=bars
    )
    return ds_id, n


def _seed_fundamentals(
    asset: str,
    *,
    periods: int = 8,
    cik: str = "0001045810",
    filed_offset_days: int = 45,
):
    ds_id = local_store.insert_manifest(
        provider="sec_edgar",
        asset_kind="stock",
        asset=asset,
        data_kind="fundamentals",
        requested_start=datetime(2020, 1, 1, tzinfo=timezone.utc),
        requested_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        actual_start=datetime(2020, 2, 14, tzinfo=timezone.utc),
        actual_end=datetime(2024, 11, 22, tzinfo=timezone.utc),
        observation_count=periods,
        payload_rows=[(i,) for i in range(periods)],
    )
    observations = []
    base = datetime(2020, 1, 1, tzinfo=timezone.utc)
    for i in range(periods):
        period_end = base + timedelta(days=90 * i)
        filed_at = period_end + timedelta(days=filed_offset_days)
        observations.append(
            ("Revenues", period_end, filed_at, 1e9 * (i + 1), "USD", "duration")
        )
    local_store.insert_fundamental_observations(
        ds_id, asset=asset, cik=cik, source="sec_edgar", observations=observations
    )
    return ds_id


def test_coverage_empty_db_reports_ineligibility(isolated_db):
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    d = r.as_dict()
    assert d["asset"] == "NVDA"
    assert d["ohlcv_count"] == 0
    assert d["technical_eligible"] is False
    assert d["fundamental_eligible"] is False
    assert "no OHLCV bars cached" in d["notes"][0]


def test_coverage_equity_with_full_history_is_eligible(isolated_db):
    """252+ daily bars + fresh + 8+ filings -> both eligible."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("stock", "NVDA", start=start, end=end, freq_days=1)
    _seed_fundamentals("NVDA", periods=8)
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    d = r.as_dict()
    assert d["technical_eligible"] is True
    assert d["fundamental_eligible"] is True


def test_coverage_freshness_window_rejects_old_data(isolated_db):
    """If actual_end is older than 90 days, technical_eligible is False."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 6, 1, tzinfo=timezone.utc)
    _seed_ohlcv("stock", "NVDA", start=start, end=end, freq_days=1)
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    assert r.technical_eligible is False


def test_coverage_fundamentals_count_below_threshold(isolated_db):
    """Fewer than 8 filings -> fundamental_eligible is False."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("stock", "NVDA", start=start, end=end, freq_days=1)
    _seed_fundamentals("NVDA", periods=4)
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    assert r.fundamental_eligible is False


def test_coverage_foreign_issuer_excluded_from_fundamentals(isolated_db):
    """A ``foreign_issuer`` error disqualifies fundamental eligibility."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("stock", "TSM", start=start, end=end, freq_days=1)
    ds_id = local_store.insert_manifest(
        provider="sec_edgar",
        asset_kind="stock",
        asset="TSM",
        data_kind="fundamentals",
        requested_start=start,
        requested_end=end,
        actual_start=None,
        actual_end=None,
        observation_count=0,
        payload_rows=[],
        error="foreign_issuer: not a US filer",
    )
    r = coverage.coverage_for(asset_kind="stock", asset="TSM")
    assert r.fundamental_eligible is False
    assert any("foreign_issuer" in e for e in r.errors)


def test_coverage_adjusted_price_availability(isolated_db):
    """adj_close present in 100% of bars -> has_adj_close True."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("stock", "AAPL", start=start, end=end, freq_days=1, adj_close=102.0)
    r = coverage.coverage_for(asset_kind="stock", asset="AAPL")
    assert r.has_adj_close is True
    assert r.adj_close_coverage == 1.0


def test_coverage_adjusted_price_missing_surfaces_low_coverage(isolated_db):
    """Yahoo's actual payload has no adj_close column -> coverage 0."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("stock", "NVDA", start=start, end=end, freq_days=1, adj_close=None)
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    assert r.has_adj_close is False
    assert r.adj_close_coverage == 0.0


def test_coverage_detects_missing_dates(isolated_db):
    """Gaps in actual range are surfaced as missing_dates."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    # Seed with freq_days=5, so 4 of 5 weekdays in any given week
    # are missing.
    _seed_ohlcv("stock", "NVDA", start=start, end=end, freq_days=5)
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    assert len(r.missing_dates) > 0


def test_coverage_crypto_no_calendar_gaps(isolated_db):
    """Crypto runs 24/7 so a calendar gap is a real gap."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("crypto", "COIN:bitcoin", start=start, end=end, freq_days=1)
    r = coverage.coverage_for(asset_kind="crypto", asset="COIN:bitcoin")
    # Should report zero missing dates when seeded daily.
    assert len(r.missing_dates) == 0


def test_coverage_universe_membership_caveat_present(isolated_db):
    """Every report carries the universe-membership caveat."""
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    assert any(
        "universe-membership" in n for n in r.notes
    )


def test_coverage_for_universe_returns_all(isolated_db):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) - timedelta(days=1)
    _seed_ohlcv("stock", "NVDA", start=start, end=end, freq_days=1)
    _seed_ohlcv("crypto", "COIN:bitcoin", start=start, end=end, freq_days=1)
    reports = coverage.coverage_for_universe(
        [("NVDA", "stock"), ("COIN:bitcoin", "crypto")]
    )
    assert "stock:NVDA" in reports
    assert "crypto:COIN:bitcoin" in reports
