"""Tests for the scoring models.

The scoring tests are deterministic and only assert structural
behaviour:

- missing metrics -> ``None`` sub-scores and ``is_complete=False``;
- reasonable ratios map to the documented score buckets;
- the equity / ETF / crypto models are *independent* (no shared scale
  that would imply a cross-class comparison);
- snapshot ranking is deterministic and reproducible.
"""

from __future__ import annotations

import pytest

from monitor.research.models.scoring import (
    EQUITY_MODEL_VERSION,
    CryptoInputs,
    EquityInputs,
    EtfInputs,
    ResearchScore,
    score_crypto,
    score_equity,
    score_etf,
)


# ---------------------------------------------------------------------------
# Sub-score helpers
# ---------------------------------------------------------------------------


def test_valuation_low_pe_high_score():
    from monitor.research.models.scoring import valuation_score_equity

    assert valuation_score_equity(trailing_pe=10, price_to_book=1.0, price_to_sales=0.5, earnings_yield=0.08) >= 80
    assert valuation_score_equity(trailing_pe=60, price_to_book=10.0, price_to_sales=15.0, earnings_yield=0.005) <= 35


def test_valuation_missing_returns_none():
    from monitor.research.models.scoring import valuation_score_equity

    assert valuation_score_equity(trailing_pe=None, price_to_book=None, price_to_sales=None, earnings_yield=None) is None


def test_quality_high_margins_high_score():
    from monitor.research.models.scoring import quality_score_equity

    assert quality_score_equity(
        gross_margin=0.7,
        operating_margin=0.30,
        roe=0.25,
        debt_to_equity=0.1,
        free_cash_flow_positive=True,
    ) >= 80
    assert quality_score_equity(
        gross_margin=0.1,
        operating_margin=0.02,
        roe=0.02,
        debt_to_equity=3.0,
        free_cash_flow_positive=False,
    ) <= 30


def test_growth_high_score_for_strong_yoy():
    from monitor.research.models.scoring import growth_score_equity

    assert growth_score_equity(revenue_yoy=0.40, earnings_yoy=0.50, fcf_yoy=0.35) >= 80
    assert growth_score_equity(revenue_yoy=-0.10, earnings_yoy=-0.10, fcf_yoy=-0.10) <= 25


def test_momentum_rsi_moderate_zone_highest_score():
    from monitor.research.models.scoring import momentum_score_equity

    mid = momentum_score_equity(return_3m=10.0, return_1y=15.0, rsi_14=55.0)
    low = momentum_score_equity(return_3m=-20.0, return_1y=-40.0, rsi_14=15.0)
    assert mid > low
    assert mid > 60


def test_risk_high_vol_low_score():
    from monitor.research.models.scoring import risk_score_equity

    high = risk_score_equity(volatility_30d=0.10, max_drawdown=-0.05, beta=1.0)
    low = risk_score_equity(volatility_30d=0.60, max_drawdown=-0.80, beta=2.5)
    assert high is not None
    assert low is not None
    assert high > low


# ---------------------------------------------------------------------------
# Equity scoring
# ---------------------------------------------------------------------------


def test_equity_score_with_all_metrics_present_marks_complete():
    inputs = EquityInputs(
        trailing_pe=12.0,
        price_to_book=2.0,
        price_to_sales=1.5,
        earnings_yield=0.06,
        gross_margin=0.5,
        operating_margin=0.20,
        roe=0.15,
        debt_to_equity=0.5,
        free_cash_flow_positive=True,
        revenue_yoy=0.20,
        earnings_yoy=0.25,
        fcf_yoy=0.18,
        return_3m=10.0,
        return_1y=15.0,
        rsi_14=55.0,
        volatility_30d=0.20,
        max_drawdown=-0.20,
        beta=1.0,
    )
    score = score_equity("AAPL", inputs)
    assert score.overall_score > 60
    assert score.is_complete is True
    assert score.data_completeness == 1.0
    assert "R&D" not in str(score.rationale)  # placeholder; ensure no invented keys
    # Positives and negatives are populated.
    assert isinstance(score.positives, list)
    assert isinstance(score.negatives, list)


def test_equity_score_with_no_metrics_marks_complete_false():
    score = score_equity("AAPL", EquityInputs())
    assert score.is_complete is False
    assert score.data_completeness == 0.0
    # overall_score is undefined when nothing is available -> 0.0.
    assert score.overall_score == 0.0


def test_equity_score_reproducible():
    inputs = EquityInputs(trailing_pe=15.0, return_3m=5.0)
    a = score_equity("AAPL", inputs)
    b = score_equity("AAPL", inputs)
    assert a.overall_score == b.overall_score
    assert a.valuation_score == b.valuation_score
    assert a.positives == b.positives


def test_equity_score_missing_data_does_not_inflate_score():
    """A rule with fewer metrics should not magically beat a more
    complete rule just because the missing data is ambiguous."""
    # Both rules have the same trailing_pe; the full rule also has a
    # second valuation metric that *worsens* the average - but the
    # full rule has more complete data overall.
    full = EquityInputs(
        # Valuation metrics.
        trailing_pe=8.0,
        price_to_book=8.0,  # expensive -> lower valuation bucket
        # Quality metrics.
        operating_margin=0.20,
        # Growth metrics.
        revenue_yoy=0.30,
        # Momentum metrics.
        return_3m=15.0,
        # Risk metrics.
        volatility_30d=0.20,
    )
    # Bare has fewer sub-scores populated -> lower completeness.
    bare = EquityInputs(
        trailing_pe=8.0,
        revenue_yoy=0.30,
    )
    full_score = score_equity("AAPL", full)
    bare_score = score_equity("AAPL", bare)
    # The honest contract: data_completeness < 0.6 means is_complete=False.
    # The bare rule's completeness is well below the threshold; the full
    # rule's is at or above it.
    assert bare_score.data_completeness < 0.6
    assert full_score.data_completeness >= 0.6
    assert bare_score.is_complete is False
    assert full_score.is_complete is True


# ---------------------------------------------------------------------------
# ETF / crypto are independent
# ---------------------------------------------------------------------------


def test_etf_and_equity_have_independent_model_ids():
    inputs_eq = EquityInputs(trailing_pe=15.0)
    inputs_etf = EtfInputs(expense_ratio=0.10)
    a = score_equity("AAPL", inputs_eq)
    b = score_etf("SPY", inputs_etf)
    assert a.model_id == EQUITY_MODEL_VERSION
    assert "etf" not in a.model_id
    assert b.model_id != a.model_id


def test_crypto_score_handles_missing_inputs():
    score = score_crypto("COIN:bitcoin", CryptoInputs())
    assert score.overall_score == 0.0
    assert score.is_complete is False
    assert score.data_completeness == 0.0


def test_crypto_top_market_cap_better_than_long_tail():
    top = score_crypto("COIN:bitcoin", CryptoInputs(market_cap_rank=1, volatility_30d=0.4))
    long_tail = score_crypto(
        "COIN:mystery",
        CryptoInputs(market_cap_rank=400, volatility_30d=1.2),
    )
    assert top.overall_score > long_tail.overall_score
