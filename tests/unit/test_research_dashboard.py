"""Tests for the dashboard's new research endpoints.

These tests use the FastAPI TestClient with the loopback configuration
so auth does not get in the way.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from monitor.dashboard.server import app
from monitor.research.models import scoring
from monitor.research.models.scoring import (
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
    ResearchScore,
)
from monitor.storage import database as db


@pytest.fixture()
def client():
    return TestClient(app, client=("127.0.0.1", 50000))


def _seed_score(symbol: str, kind: str = "stock", score: float = 70.0) -> ResearchScore:
    return ResearchScore(
        symbol=symbol,
        asset_kind=kind,
        model_id=scoring.EQUITY_MODEL_VERSION if kind == "stock" else scoring.ETF_MODEL_VERSION,
        overall_score=score,
        valuation_score=score,
        quality_score=score,
        growth_score=score,
        momentum_score=score,
        risk_score=score,
        data_completeness=0.8,
        rationale={"valuation": f"Score {score:.0f}/100."},
        positives=[],
        negatives=[],
        risks=["Read the docs"],
        is_complete=True,
    )


def test_opportunities_endpoint_returns_persisted_snapshots(client):
    snap = _seed_score("AAPL", "stock", 84.0)
    db.record_research_snapshot(
        symbol=snap.symbol,
        asset_kind=snap.asset_kind,
        model_id=snap.model_id,
        scoring_model_version=snap.model_id.split("-")[-1],
        overall_score=snap.overall_score,
        valuation_score=snap.valuation_score,
        quality_score=snap.quality_score,
        growth_score=snap.growth_score,
        momentum_score=snap.momentum_score,
        risk_score=snap.risk_score,
        data_completeness=snap.data_completeness,
        rationale=snap.rationale,
        risks=snap.risks,
        positives=snap.positives,
        negatives=snap.negatives,
        is_complete=snap.is_complete,
    )
    r = client.get("/api/research/opportunities?asset_kind=stock&min_score=80&limit=5")
    assert r.status_code == 200
    body = r.json()
    assert any(s["symbol"] == "AAPL" and s["overall_score"] >= 80 for s in body)


def test_opportunities_unknown_asset_kind_rejected(client):
    r = client.get("/api/research/opportunities?asset_kind=bonds")
    assert r.status_code == 400


def test_fundamentals_returns_data_when_provider_stubbed(client):
    fake = MagicMock()
    fake.fetch_concept = MagicMock(return_value=[])
    with patch("monitor.research.fetch_metrics_for_ticker", return_value={}), \
         patch("monitor.research.fetch_ratio_snapshot", return_value=None):
        r = client.get("/api/research/fundamentals/AAPL")
    assert r.status_code == 200
    body = r.json()
    assert body["symbol"] == "AAPL"


def test_news_endpoint_returns_recent_items(client):
    db.upsert_news_item(
        source="test",
        source_id="abc",
        title="AAPL news",
        url="https://example.invalid/x",
        symbols=("AAPL",),
        category="press",
        published_at=datetime.now(timezone.utc),
    )
    r = client.get("/api/research/news?symbols=AAPL&limit=10")
    assert r.status_code == 200
    body = r.json()
    assert any("AAPL news" in (it["title"] or "") for it in body["items"])


def test_reports_endpoint_returns_recent_reports(client):
    payload = {"candidates": [], "score_deltas": [], "notable_news": [], "upcoming_events": [], "risk_warnings": ["x"]}
    db.record_research_report(
        period="daily",
        period_start=datetime.now(timezone.utc),
        period_end=datetime.now(timezone.utc),
        scoring_model_version="equity-v1",
        body_markdown="*body*",
        payload=payload,
    )
    r = client.get("/api/research/reports?limit=5")
    assert r.status_code == 200
    body = r.json()
    assert body["reports"]
    assert body["reports"][0]["period"] == "daily"


def test_snapshot_endpoint_finds_matching_symbol(client):
    snap = _seed_score("MSFT", "stock", 75.0)
    db.record_research_snapshot(
        symbol=snap.symbol,
        asset_kind=snap.asset_kind,
        model_id=snap.model_id,
        scoring_model_version=snap.model_id.split("-")[-1],
        overall_score=snap.overall_score,
        valuation_score=snap.valuation_score,
        quality_score=snap.quality_score,
        growth_score=snap.growth_score,
        momentum_score=snap.momentum_score,
        risk_score=snap.risk_score,
        data_completeness=snap.data_completeness,
        rationale=snap.rationale,
        risks=snap.risks,
        positives=snap.positives,
        negatives=snap.negatives,
        is_complete=snap.is_complete,
    )
    r = client.get("/api/research/snapshot/MSFT")
    assert r.status_code == 200
    body = r.json()
    assert body["snapshots"]


def test_scan_endpoint_runs_synchronously(client):
    with patch(
        "monitor.research.scan_universe",
        return_value=__import__(
            "monitor.research.models.scanner", fromlist=["ScanReport"]
        ).ScanReport(job_id="t", started_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc), universe_kind="stock", universe_size=2, scanned=2, skipped=0, persisted=0, actionable=0),
    ):
        r = client.post("/api/research/scan")
    assert r.status_code == 200
    body = r.json()
    assert "stock" in body and "etf" in body and "crypto" in body
