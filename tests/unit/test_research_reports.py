"""Tests for the report renderer and persistence."""

from __future__ import annotations

from datetime import datetime, timezone

from monitor.research.reports import (
    ReportPayload,
    build_daily_payload,
    build_weekly_payload,
    render_markdown,
)


def _score_dict(symbol: str, score: float, asset_class: str = "equity") -> dict:
    return {"symbol": symbol, "class": asset_class, "overall_score": score}


def test_daily_payload_includes_candidates():
    payload = build_daily_payload(
        top_equities=[_score_dict("AAPL", 82.0), _score_dict("MSFT", 79.5)],
        top_etfs=[_score_dict("SPY", 71.0, asset_class="etf")],
        top_cryptos=[_score_dict("BTC", 65.0, asset_class="crypto")],
        news=[],
        risk_warnings=["Personal-use scoring model"],
    )
    assert payload.period_label.startswith("daily-")
    assert len(payload.candidates) == 4
    classes = {c["class"] for c in payload.candidates}
    assert classes == {"equity", "etf", "crypto"}


def test_render_markdown_includes_required_sections():
    payload = ReportPayload(
        period_label="daily-2025-02-01",
        candidates=[_score_dict("AAPL", 90.0)],
        score_deltas=[],
        notable_news=[
            {
                "title": "Big news",
                "url": "https://example.com",
                "symbols": "AAPL",
                "published_at": "2025-02-01",
            }
        ],
        risk_warnings=["Read the docs"],
    )
    md = render_markdown(payload)
    assert "Monitor System research - daily-2025-02-01" in md
    assert "Top candidates" in md
    assert "Recent news" in md
    assert "Big news" in md
    assert "AAPL" in md
    assert "Risk warnings" in md
    assert "starting configuration" in md.lower()


def test_render_markdown_safely_handles_missing_url():
    payload = ReportPayload(
        period_label="weekly-2025-02",
        candidates=[_score_dict("X", 80.0)],
        score_deltas=[],
        notable_news=[
            {
                "title": "No link",
                "url": "",
                "symbols": "X",
                "published_at": "2025-02-01",
            }
        ],
    )
    md = render_markdown(payload)
    assert "No link" in md


def test_weekly_payload_carries_score_changes():
    payload = build_weekly_payload(
        top_equities=[_score_dict("AAPL", 90.0)],
        top_etfs=[],
        top_cryptos=[],
        score_changes=[
            {
                "symbol": "AAPL",
                "previous_score": 80.0,
                "current_score": 90.0,
                "delta": "+10.0",
            }
        ],
        news=[],
    )
    assert payload.period_label.startswith("weekly-")
    assert payload.score_deltas[0]["symbol"] == "AAPL"
    assert payload.score_deltas[0]["delta"] == "+10.0"
