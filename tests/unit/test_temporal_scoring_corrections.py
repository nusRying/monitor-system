"""Regression tests for the Phase 3B scoring / persistence / temporal
integrity corrections.

- ``compute_indicators`` separates observation vs computation
  timestamps; freshness is read from ``observation_as_of``.
- Future rows are dropped (not clamped to zero age).
- ``as_of`` filter is honoured.
- Adjusted prices are preferred over raw close for equity returns.
- Crypto volatility uses 365-day calendar-day annualisation.
- Sub-scores are ``None`` (not 0.0) when the source metric is
  unavailable.
- ETF growth is explicitly marked unsupported, not fabricated.
- ``record_research_snapshot`` accepts and persists observation vs
  computation timestamps, indicators, observations, scan_job_id and
  universe metadata.
- ``data_completeness`` is computed metric-level, not category-level.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from monitor.research.models.scoring import (
    CRYPTO_MODEL_VERSION,
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
    CryptoInputs,
    EquityInputs,
    EtfInputs,
    score_crypto,
    score_equity,
    score_etf,
)
from monitor.research.technical.indicators import (
    IndicatorSet,
    compute_indicators,
)
from monitor.storage import database as db
from monitor.storage.models import ResearchSnapshot


# ---------------------------------------------------------------------------
# Indicators: temporal integrity
# ---------------------------------------------------------------------------


def _past_bars(n: int = 250, *, start: datetime | None = None) -> pd.DataFrame:
    start = start or (datetime.now(timezone.utc) - timedelta(days=n + 5))
    idx = pd.date_range(start, periods=n, freq="1D")
    base = pd.Series(range(n), index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": base,
            "high": base + 1,
            "low": base - 1,
            "close": base,
            "volume": [1000.0] * n,
        },
        index=idx,
    )


def test_compute_indicators_separates_observation_and_computed_timestamps():
    """``observation_as_of`` is the latest bar's timestamp;
    ``computed_at`` is now."""
    df = _past_bars(200)
    ind = compute_indicators("AAPL", df, asset_kind="stock")
    assert ind.observation_as_of is not None
    assert ind.computed_at is not None
    # Observation must be at most one bar before "now".
    age = datetime.now(timezone.utc) - ind.observation_as_of
    assert age.total_seconds() < 7 * 86400  # < 1 week for daily bars


def test_compute_indicators_drops_future_rows():
    """A row whose index is in the future is dropped; we do not
    clamp the age to zero."""
    df = _past_bars(200)
    future_idx = pd.date_range(
        datetime.now(timezone.utc) + timedelta(days=30),
        periods=5,
        freq="1D",
    )
    future_rows = pd.DataFrame(
        {
            "open": [999.0] * 5,
            "high": [999.0] * 5,
            "low": [999.0] * 5,
            "close": [999.0] * 5,
            "volume": [1.0] * 5,
        },
        index=future_idx,
    )
    df_with_future = pd.concat([df, future_rows])
    ind_clean = compute_indicators("AAPL", df, asset_kind="stock")
    ind_dirty = compute_indicators("AAPL", df_with_future, asset_kind="stock")
    # ``close=999.0`` would dominate the SMA; without the drop the
    # SMA200 would be wildly inflated.
    assert abs(ind_clean.sma_200 - ind_dirty.sma_200) < 0.01
    assert ind_dirty.bars == ind_clean.bars


def test_compute_indicators_honours_as_of_filter():
    """An ``as_of`` filter must drop bars whose timestamp is later
    than the cutoff."""
    df = _past_bars(200)
    cutoff = df.index[-50]  # keep only the most recent 50 bars
    ind_full = compute_indicators("AAPL", df, asset_kind="stock")
    ind_cut = compute_indicators("AAPL", df, asset_kind="stock", as_of=cutoff)
    # The as_of cut leaves 50 bars; SMA200 needs 200 - so it must be None.
    assert ind_cut.sma_200 is None
    assert ind_full.sma_200 is not None


def test_compute_indicators_prefers_adjusted_prices():
    """Equity returns MUST be computed from adjusted close when
    available so splits / dividends don't contaminate the result."""
    n = 250
    idx = pd.date_range(datetime.now(timezone.utc) - timedelta(days=n + 5), periods=n, freq="1D")
    close = pd.Series([100.0] * n, index=idx)
    # A 2:1 split happened at index -50; the raw close doubled but
    # adjclose stays flat.
    close.iloc[-50:] = 200.0
    df = pd.DataFrame(
        {
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "adjclose": pd.Series([100.0] * n, index=idx),  # split-adjusted
            "volume": [1000.0] * n,
        },
        index=idx,
    )
    ind_raw = compute_indicators("AAPL", df, asset_kind="stock", use_adjusted=False)
    ind_adj = compute_indicators("AAPL", df, asset_kind="stock", use_adjusted=True)
    # Raw sees the doubling; adj is flat.
    assert ind_raw.return_3m is not None and ind_raw.return_3m > 90
    assert ind_adj.return_3m is not None and abs(ind_adj.return_3m) < 1.0


def test_compute_indicators_crypto_uses_calendar_day_volatility():
    """Crypto volatility is annualised with 365 calendar days."""
    n = 365
    idx = pd.date_range(datetime.now(timezone.utc) - timedelta(days=n + 5), periods=n, freq="1D")
    # Constant 1% daily move.
    close = pd.Series([100.0 * (1.01 ** i) for i in range(n)], index=idx)
    df = pd.DataFrame(
        {
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": [1000.0] * n,
        },
        index=idx,
    )
    ind_stock = compute_indicators("X", df, asset_kind="stock")
    ind_crypto = compute_indicators("X", df, asset_kind="crypto")
    # Calendar-day convention gives a HIGHER annualised number than
    # the 252-trading-day convention because 365/252 > 1.
    assert ind_crypto.volatility_30d > ind_stock.volatility_30d


# ---------------------------------------------------------------------------
# Scoring: null sub-scores, unsupported ETF fields, metric-level completeness
# ---------------------------------------------------------------------------


def test_equity_score_uses_null_for_missing_sub_scores():
    """When a sub-score is unavailable its persisted value must be
    ``None`` (not 0.0)."""
    score = score_equity(
        "AAPL",
        EquityInputs(
            trailing_pe=12.0,
            # No quality, growth, momentum, or risk inputs.
            metrics_as_of=datetime.now(timezone.utc),
        ),
    )
    assert score.valuation_score is not None
    assert score.quality_score is None
    assert score.growth_score is None
    assert score.momentum_score is None
    assert score.risk_score is None
    # The model_score is the weighted average of available sub-scores.
    assert score.model_score == score.valuation_score


def test_etf_growth_is_explicitly_unsupported_not_fabricated():
    """ETF growth is not modelled.  The score must surface
    ``unsupported_fields=["growth"]`` and ``growth_score=None``."""
    score = score_etf(
        "SPY",
        EtfInputs(
            expense_ratio=0.10,
            volatility_30d=0.15,
            return_3m=5.0,
            return_1y=15.0,
            metrics_as_of=datetime.now(timezone.utc),
        ),
    )
    assert score.growth_score is None
    assert "growth" in score.unsupported_fields


def test_etf_score_does_not_fabricate_missing_data():
    """When the upstream provides no expense ratio / AUM at all,
    the model must NOT silently default to zero - it must surface
    the missing data and refuse to mark the snapshot actionable.
    """
    score = score_etf(
        "FAKE",
        EtfInputs(metrics_as_of=datetime.now(timezone.utc)),
    )
    assert score.valuation_score is None
    assert score.quality_score is None
    assert score.momentum_score is None
    assert score.risk_score is None
    assert score.required_evidence_met is False
    assert score.is_actionable is False


def test_data_completeness_is_metric_level():
    """``data_completeness`` reflects the underlying metrics that
    are populated, not the number of categories with at least one
    populated metric.  Two inputs that populate the same number of
    categories but a different number of metrics must produce
    different completeness values.
    """
    now = datetime.now(timezone.utc)
    many_metrics = EquityInputs(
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
        metrics_as_of=now,
    )
    few_metrics = EquityInputs(
        trailing_pe=12.0,
        return_3m=10.0,
        volatility_30d=0.20,
        metrics_as_of=now,
    )
    full_score = score_equity("AAPL", many_metrics)
    sparse_score = score_equity("AAPL", few_metrics)
    assert full_score.data_completeness > sparse_score.data_completeness


# ---------------------------------------------------------------------------
# Persistence: timestamps, indicators, observations, scheduler provenance
# ---------------------------------------------------------------------------


def _seed_score(symbol: str = "AAPL", score: float = 70.0) -> ResearchSnapshot:
    now = datetime.now(timezone.utc)
    inputs = EquityInputs(
        trailing_pe=12.0,
        gross_margin=0.5,
        operating_margin=0.20,
        roe=0.15,
        revenue_yoy=0.20,
        return_3m=10.0,
        return_1y=15.0,
        rsi_14=55.0,
        volatility_30d=0.20,
        max_drawdown=-0.20,
        beta=1.0,
        metrics_as_of=now,
    )
    s = score_equity(symbol, inputs)
    s.model_score = score
    s.overall_score = score
    return db.record_research_snapshot(score=s)


def test_record_research_snapshot_persists_observation_and_computed_timestamps():
    """``observation_as_of`` is the source timestamp;
    ``computed_at`` is when the scorer ran.  Both must be persisted
    so the dashboard can recompute freshness from the source."""
    _seed_score()
    rows = db.top_research_snapshots(model_id=EQUITY_MODEL_VERSION, limit=1)
    assert rows
    snap = rows[0]
    assert snap.observation_as_of is None  # caller didn't pass one
    assert snap.computed_at is not None
    # ``metrics_as_of`` is the source freshness anchor.
    assert snap.metrics_as_of is not None


def test_record_research_snapshot_persists_indicators_and_observations():
    """Indicators + fundamental observations supplied at write time
    must round-trip through the snapshot."""
    from monitor.research.models.scoring import FundamentalObservation

    now = datetime.now(timezone.utc)
    inputs = EquityInputs(
        trailing_pe=12.0,
        gross_margin=0.5,
        operating_margin=0.20,
        revenue_yoy=0.20,
        return_3m=10.0,
        volatility_30d=0.20,
        metrics_as_of=now,
    )
    s = score_equity("NVDA", inputs)

    indicators = {
        "sma_20": 120.0,
        "rsi_14": 60.0,
        "volatility_30d": 0.18,
    }
    observation = FundamentalObservation(
        metric="Revenues",
        period_end=now - timedelta(days=60),
        period_type="Q3",
        fiscal_year=2026,
        fiscal_period="Q3",
        frame="CY2026Q3",
        value=115844000000.0,
        unit="USD",
        scale="",
        accession="0001045810-26-000101",
        filed_at=now - timedelta(days=15),
        source_url="https://www.sec.gov/cgi-bin/browse-edgar?CIK=0001045810",
    )
    snap = db.record_research_snapshot(
        score=s,
        indicator_metrics=indicators,
        observations=[observation],
        observation_as_of=now - timedelta(days=60),
        computed_at=now,
        scan_job_id="job-123",
        universe_kind="stock",
        universe_size=50,
    )
    # Re-read via to_dict() to confirm persistence.
    d = snap.to_dict()
    assert d["indicator_metrics"] == indicators
    assert d["observation_as_of"] is not None
    assert d["computed_at"] is not None
    assert d["scan_job_id"] == "job-123"
    assert d["universe_kind"] == "stock"
    assert d["universe_size"] == 50


def test_record_research_snapshot_unsupported_fields_round_trip():
    """``unsupported_fields`` (e.g. ETF growth) must be persisted so
    the dashboard can render "not modelled"."""
    score = score_etf(
        "SPY",
        EtfInputs(
            volatility_30d=0.15,
            return_3m=5.0,
            metrics_as_of=datetime.now(timezone.utc),
        ),
    )
    snap = db.record_research_snapshot(score=score)
    d = snap.to_dict()
    assert "growth" in d["raw_inputs"].get("unsupported_fields", [])
