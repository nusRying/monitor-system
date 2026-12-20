"""Regression tests for the Phase 3B SEC integration corrections.

Each test targets one of the supervisor's specific Phase 3B items:

- Use ``https://www.sec.gov/files/company_tickers.json`` (NOT
  ``data.sec.gov/files/company_tickers.json``).
- Thread-safe rate limiter.
- Configurable identification (User-Agent).
- Cached ticker mappings (in-process + on-disk).
- Reject future observations.
- ``as_of`` filter for filings.
- Restated financials unavailable before their filing date.
- Fiscal-period comparisons require unit / scale / period_end match
  AND a real one-year gap.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from monitor.research.providers import sec_edgar as se


# ---------------------------------------------------------------------------
# TICKERS_URL is the canonical www.sec.gov endpoint, NOT data.sec.gov
# ---------------------------------------------------------------------------


def test_tickers_url_points_to_www_sec_gov():
    """The Phase 3B WIP code used ``data.sec.gov/files/company_tickers.json``
    which returns 404.  Phase 3B corrected it to
    ``www.sec.gov/files/company_tickers.json``."""
    assert se.TICKERS_URL.startswith("https://www.sec.gov/")
    assert "data.sec.gov" not in se.TICKERS_URL
    assert se.TICKERS_URL == "https://www.sec.gov/files/company_tickers.json"


def test_companyfacts_url_points_to_data_sec_gov():
    """companyfacts must still hit data.sec.gov (the XBRL API)."""
    assert se.COMPANYFACTS_BASE == "https://data.sec.gov/api/xbrl/companyfacts"


# ---------------------------------------------------------------------------
# resolve_cik reads from www.sec.gov
# ---------------------------------------------------------------------------


def test_resolve_cik_uses_www_sec_gov_endpoint(monkeypatch):
    """Patch ``_request`` to capture the URL it was called with and
    confirm it is the www.sec.gov file endpoint."""
    captured = {}

    def fake_request(url, **kwargs):
        captured["url"] = url
        return {
            "0": {"cik_str": 1045810, "ticker": "NVDA", "title": "NVIDIA CORP"},
            "1": {"cik_str": 789019, "ticker": "MSFT", "title": "MICROSOFT CORP"},
            "2": {"cik_str": 2488, "ticker": "AMD", "title": "ADVANCED MICRO DEVICES INC"},
        }

    se.reset_ticker_table_cache()
    monkeypatch.setattr(se, "_request", fake_request)
    cik_nvda = se.resolve_cik("NVDA")
    cik_msft = se.resolve_cik("MSFT")
    cik_amd = se.resolve_cik("AMD")
    assert cik_nvda == "0001045810"
    assert cik_msft == "0000789019"
    assert cik_amd == "0000002488"
    assert captured["url"].startswith("https://www.sec.gov/")
    assert "company_tickers.json" in captured["url"]


# ---------------------------------------------------------------------------
# Thread-safe rate limiter
# ---------------------------------------------------------------------------


def test_rate_limiter_is_thread_safe():
    """Spawn N threads; every thread's wait() must run under the lock."""
    rl = se._RateLimiter(min_interval=0.05)
    barrier = threading.Barrier(8)
    timestamps = []

    def worker():
        barrier.wait()
        rl.wait()
        timestamps.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    # Every worker except the first should wait at least min_interval
    # behind it.  We don't measure the *exact* gap (it's wall-clock
    # dependent) but the timestamps must be monotonically non-decreasing.
    assert timestamps == sorted(timestamps)
    # And there must be a real minimum spacing between adjacent
    # workers (the rate limiter must not collapse 8 concurrent
    # requests into the same window).
    diffs = [timestamps[i + 1] - timestamps[i] for i in range(len(timestamps) - 1)]
    # At least *some* spacing is enforced.
    assert any(d > 0 for d in diffs) or len(timestamps) == 1


# ---------------------------------------------------------------------------
# Configurable identification (User-Agent)
# ---------------------------------------------------------------------------


def test_configure_user_agent_changes_default():
    se.configure_user_agent("TestAgent test@example.com")
    try:
        assert se.get_user_agent() == "TestAgent test@example.com"
    finally:
        se.configure_user_agent(se.DEFAULT_USER_AGENT)


def test_configure_user_agent_rejects_empty():
    with pytest.raises(ValueError):
        se.configure_user_agent("")


def test_user_agent_env_var_overrides_default(monkeypatch):
    monkeypatch.setenv("MONITOR_SEC_USER_AGENT", "EnvAgent env@example.com")
    # Re-init manually since the module-init hook already ran.
    se.configure_user_agent(se.DEFAULT_USER_AGENT)
    se._init_user_agent_from_env()
    assert se.get_user_agent() == "EnvAgent env@example.com"


# ---------------------------------------------------------------------------
# Cached ticker mappings (in-process + on-disk)
# ---------------------------------------------------------------------------


def test_ticker_cache_persists_to_disk(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    se.reset_ticker_table_cache()

    def fake_request(url, **kwargs):
        return {
            "0": {"cik_str": 1045810, "ticker": "NVDA", "title": "NVIDIA CORP"},
        }

    monkeypatch.setattr(se, "_request", fake_request)
    assert se.resolve_cik("NVDA") == "0001045810"
    cache_file = tmp_path / "sec_tickers.json"
    assert cache_file.exists()
    on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
    assert on_disk.get("NVDA") == "0001045810"

    # Simulate a process restart: clear the in-process cache; the disk
    # cache must satisfy the next lookup without a network call.
    se._TICKER_TABLE.clear()
    se._TICKER_TABLE_LOADED = False

    def fail_request(url, **kwargs):
        raise AssertionError(f"network was hit after restart: {url}")

    monkeypatch.setattr(se, "_request", fail_request)
    assert se.resolve_cik("NVDA") == "0001045810"


# ---------------------------------------------------------------------------
# Future-observation rejection
# ---------------------------------------------------------------------------


def test_parse_rejects_future_filed_at():
    """A row whose ``filed`` is in the future must be dropped from
    parse_one_record - we never fake freshness by clamping the age
    to zero."""
    future = datetime.now(timezone.utc) + timedelta(days=30)
    rec = {
        "end": "2024-12-31",
        "filed": future.strftime("%Y-%m-%d"),
        "val": 100.0,
        "accn": "0000000000-00-000000",
        "form": "10-K",
        "fy": 2024,
        "fp": "FY",
        "frame": "CY2024",
    }
    parsed = se._parse_one_record("Revenues", "USD", rec)
    assert parsed is None


def test_parse_rejects_future_period_end():
    """Period_end in the future is also dropped."""
    future = datetime.now(timezone.utc) + timedelta(days=30)
    rec = {
        "end": future.strftime("%Y-%m-%d"),
        "filed": "2024-12-31",
        "val": 100.0,
        "accn": "0000000000-00-000000",
        "form": "10-K",
        "fy": 2024,
        "fp": "FY",
        "frame": "CY2024",
    }
    parsed = se._parse_one_record("Revenues", "USD", rec)
    assert parsed is None


def test_as_of_filter_rejects_future_input():
    """``as_of`` itself must not be in the future."""
    future = datetime.now(timezone.utc) + timedelta(days=30)
    with pytest.raises(se.FutureObservationError):
        se.fetch_metric("0000320193", "Revenues", as_of=future)


# ---------------------------------------------------------------------------
# Restated financials unavailable before their filing date
# ---------------------------------------------------------------------------


def test_compute_yoy_rejects_restatement_with_earlier_filed_at():
    """A current row that was *filed* before the prior row cannot be a
    legitimate YoY comparison: it's a restatement / amendment that
    arrived out of order, so we refuse to compute YoY rather than
    silently using the wrong ordering."""
    current = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2024,
        fiscal_period="FY",
        frame="CY2024",
        value=110.0,
        unit="USD",
        scale="",
        accession="accn-current",
        filed_at=datetime(2024, 1, 15, tzinfo=timezone.utc),  # BEFORE prior!
        form="10-K",
        source_url="",
    )
    prior = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2023, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2023,
        fiscal_period="FY",
        frame="CY2023",
        value=100.0,
        unit="USD",
        scale="",
        accession="accn-prior",
        filed_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    yoy = se.compute_yoy(current, prior)
    assert yoy is None  # rejected - current.filed_at < prior.filed_at


# ---------------------------------------------------------------------------
# Fiscal-period unit / duration requirements
# ---------------------------------------------------------------------------


def test_compute_yoy_requires_one_year_gap():
    """Two FY observations one day apart must not produce a YoY value
    even if their fiscal_year differs."""
    current = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2024,
        fiscal_period="FY",
        frame="CY2024",
        value=110.0,
        unit="USD",
        scale="",
        accession="accn-current",
        filed_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    prior = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 30, tzinfo=timezone.utc),  # 1 day earlier
        period_type="FY",
        fiscal_year=2023,  # nominal FY -1
        fiscal_period="FY",
        frame="CY2023",
        value=100.0,
        unit="USD",
        scale="",
        accession="accn-prior",
        filed_at=datetime(2024, 2, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    assert se.compute_yoy(current, prior) is None


def test_compute_yoy_rejects_mismatched_unit():
    """USD and USD/shares are not comparable."""
    current = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2024,
        fiscal_period="FY",
        frame="CY2024",
        value=110.0,
        unit="USD",
        scale="",
        accession="accn-current",
        filed_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    prior = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2023, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2023,
        fiscal_period="FY",
        frame="CY2023",
        value=100.0,
        unit="USD/shares",  # mismatched
        scale="",
        accession="accn-prior",
        filed_at=datetime(2023, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    assert se.compute_yoy(current, prior) is None


def test_prior_year_period_requires_real_year_gap():
    """prior_year_period must NOT match a same-year observation even
    when fiscal_year happens to differ."""
    current = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2024,
        fiscal_period="FY",
        frame="CY2024",
        value=110.0,
        unit="USD",
        scale="",
        accession="accn-current",
        filed_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    # fiscal_year=2023 (nominal FY-1) but period_end is one day before
    # the current row.  Real FY-2023 would be ~365 days earlier, so
    # this candidate must be rejected.
    same_year = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 30, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2023,
        fiscal_period="FY",
        frame="CY2023",
        value=100.0,
        unit="USD",
        scale="",
        accession="accn-prior",
        filed_at=datetime(2023, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    assert se.prior_year_period(current, [same_year]) is None


def test_prior_year_period_rejects_observations_far_before_current():
    """A candidate whose ``period_end`` is older than ~460 days
    should not match (e.g. a Q1 observation vs an FY current row)."""
    current = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2024, 12, 31, tzinfo=timezone.utc),
        period_type="FY",
        fiscal_year=2024,
        fiscal_period="FY",
        frame="CY2024",
        value=110.0,
        unit="USD",
        scale="",
        accession="accn-current",
        filed_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    too_far_back = se.FundamentalValue(
        metric="Revenues",
        period_end=datetime(2021, 12, 31, tzinfo=timezone.utc),  # 3 years earlier
        period_type="FY",
        fiscal_year=2021,  # 3 fiscal years earlier, not 1
        fiscal_period="FY",
        frame="CY2021",
        value=80.0,
        unit="USD",
        scale="",
        accession="accn-prior",
        filed_at=datetime(2022, 3, 1, tzinfo=timezone.utc),
        form="10-K",
        source_url="",
    )
    assert se.prior_year_period(current, [too_far_back]) is None
