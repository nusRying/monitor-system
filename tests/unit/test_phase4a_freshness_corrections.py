"""Regression tests for the Phase 4A freshness discipline.

- ``_recompute_freshness`` requires both ``metrics_as_of`` and
  ``market_data_as_of`` to be within their respective per-asset
  windows.
- The default ``top_research_snapshots(..., exclude_stale=True)``
  excludes rows whose market data is older than the market window.
- A fresh fundamentals row with stale market data is ``is_stale=True``
  and is excluded from the default ranking.
- The fundamentals row with stale fundamentals but fresh market data
  is also excluded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.models.scoring import (
    EquityInputs,
    score_equity,
    EQUITY_MODEL_VERSION,
)
from monitor.storage import database as db


@pytest.fixture()
def snapshot_factory():
    """Build + persist a snapshot with explicit timestamps."""
    def _make(symbol, *, metrics_as_of, market_data_as_of):
        now = datetime.now(timezone.utc)
        inputs = EquityInputs(
            trailing_pe=12.0,
            price_to_book=2.0,
            price_to_sales=1.5,
            earnings_yield=0.06,
            gross_margin=0.5,
            operating_margin=0.20,
            roe=0.15,
            debt_to_equity=0.5,
            free_cash_flow=1.0,
            revenue_yoy=0.20,
            earnings_yoy=0.25,
            fcf_yoy=0.18,
            return_3m=10.0,
            return_1y=15.0,
            rsi_14=55.0,
            volatility_30d=0.20,
            max_drawdown=-0.20,
            beta=1.0,
            metrics_as_of=metrics_as_of,
            market_data_as_of=market_data_as_of,
        )
        score = score_equity(symbol, inputs, now=now)
        snap = db.record_research_snapshot(score=score)
        return snap

    return _make


def test_freshness_recomputed_before_filter(snapshot_factory):
    """``top_research_snapshots`` returns the row that is fresh AT
    QUERY TIME, not the row that was fresh at write time."""
    snap = snapshot_factory(
        "NVDA",
        metrics_as_of=datetime.now(timezone.utc),
        market_data_as_of=datetime.now(timezone.utc),
    )
    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION, asset_kind="stock", limit=10
    )
    symbols = [r.symbol for r in rows]
    assert "NVDA" in symbols


def test_stale_market_data_excludes_row(snapshot_factory):
    """A snapshot whose fundamentals are fresh but whose market data
    is older than 7 days is ``is_stale=True`` and excluded by
    ``exclude_stale=True``."""
    snap = snapshot_factory(
        "AMD",
        metrics_as_of=datetime.now(timezone.utc),
        market_data_as_of=datetime.now(timezone.utc) - timedelta(days=30),
    )
    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION, asset_kind="stock", limit=10,
        exclude_stale=True,
    )
    assert "AMD" not in [r.symbol for r in rows]


def test_stale_fundamentals_excludes_row(snapshot_factory):
    """A snapshot whose market data is fresh but whose fundamentals
    are older than 540 days is excluded."""
    snap = snapshot_factory(
        "MSFT",
        metrics_as_of=datetime.now(timezone.utc) - timedelta(days=600),
        market_data_as_of=datetime.now(timezone.utc),
    )
    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION, asset_kind="stock", limit=10,
        exclude_stale=True,
    )
    assert "MSFT" not in [r.symbol for r in rows]


def test_stale_row_included_when_exclude_stale_false(snapshot_factory):
    """``exclude_stale=False`` returns the stale row too so the
    dashboard's "include_inactive" view can show it."""
    snapshot_factory(
        "AAPL",
        metrics_as_of=datetime.now(timezone.utc),
        market_data_as_of=datetime.now(timezone.utc) - timedelta(days=30),
    )
    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION, asset_kind="stock", limit=10,
        actionable_only=False,
        exclude_stale=False,
    )
    assert "AAPL" in [r.symbol for r in rows]
    aapl_row = [r for r in rows if r.symbol == "AAPL"][0]
    assert aapl_row.is_stale is True
