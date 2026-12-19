"""Tests for the Phase 3 fundamentals provider (SEC EDGAR).

All tests are deterministic; we never hit the network. The fetcher is
patched so the XBRL parser logic is exercised without SEC rate-limits.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from monitor.research.providers import sec_edgar


def _xbrl_response(units: dict | None = None) -> dict:
    return {
        "cik": 320193,
        "taxonomy": "us-gaap",
        "tag": "Revenues",
        "label": "Revenues",
        "units": units or {"USD": []},
    }


def test_normalize_cik_pads_numeric():
    assert sec_edgar.normalize_cik("320193") == "0000320193"
    assert sec_edgar.normalize_cik("0000320193") == "0000320193"


def test_concept_for_known_metrics():
    assert sec_edgar.concept_for("revenue") == "Revenues"
    assert sec_edgar.concept_for("net_income") == "NetIncomeLoss"
    assert sec_edgar.concept_for("totally_made_up") is None


def test_metric_slug_normalises_special_chars():
    assert sec_edgar.metric_slug("R&D Expense") == "rd_expense"
    assert sec_edgar.metric_slug("  Net Income!! ") == "net_income"


def test_fetch_concept_handles_missing_units():
    # The submissions lookup happens lazily (only when normalize_cik
    # cannot resolve via cache); use an explicit numeric CIK to skip
    # that path.
    payload = _xbrl_response(units=None)
    with patch.object(sec_edgar, "_request", return_value=payload) as req:
        rows = sec_edgar.fetch_concept("320193", "Revenues")
    assert rows == []
    req.assert_called_once()


def test_fetch_concept_parses_and_sorts():
    payload = _xbrl_response(
        {
            "USD": [
                {
                    "start": "2024-09-29",
                    "end": "2024-12-31",
                    "val": 100.0,
                    "accn": "0000320193-25-000001",
                    "fy": 2024,
                    "fp": "Q1",
                    "form": "10-Q",
                    "filed": "2025-02-01",
                    "frame": "CY2024Q4",
                },
                {
                    "start": "2024-09-29",
                    "end": "2025-09-28",
                    "val": 400.0,
                    "accn": "0000320193-25-000010",
                    "fy": 2025,
                    "fp": "FY",
                    "form": "10-K",
                    "filed": "2025-11-01",
                    "frame": "CY2025",
                },
            ]
        }
    )
    with patch.object(sec_edgar, "_request", return_value=payload):
        rows = sec_edgar.fetch_concept("AAPL", "Revenues", max_periods=4)
    assert len(rows) == 2
    # Sorted by end descending -> 2025 first.
    assert rows[0].value == 400.0
    assert rows[0].end == datetime(2025, 9, 28, tzinfo=timezone.utc)
    assert rows[0].fiscal_year == 2025
    assert rows[0].form == "10-K"
    assert rows[1].value == 100.0


def test_fetch_concept_skips_rows_with_missing_end():
    payload = _xbrl_response(
        {"USD": [{"val": 1.0, "filed": "2025-01-01", "end": None}]}
    )
    with patch.object(sec_edgar, "_request", return_value=payload):
        rows = sec_edgar.fetch_concept("AAPL", "Revenues")
    assert rows == []


def test_fetch_concept_skips_rows_with_non_numeric_val():
    payload = _xbrl_response(
        {"USD": [{"end": "2025-01-01", "filed": "2025-01-02", "val": "not-a-number"}]}
    )
    with patch.object(sec_edgar, "_request", return_value=payload):
        rows = sec_edgar.fetch_concept("AAPL", "Revenues")
    assert rows == []


def test_sec_edgar_rate_limited_propagates():
    import requests

    fake = MagicMock()
    fake.status_code = 429
    fake.headers = {"Retry-After": "1"}
    fake.text = "too many requests"
    fake.raise_for_status = lambda: None
    with patch.object(sec_edgar.requests, "get", return_value=fake):
        with pytest.raises(sec_edgar.SecEdgarRateLimited):
            sec_edgar._request("/x")
