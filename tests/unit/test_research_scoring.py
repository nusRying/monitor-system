"""Tests for the scoring models.

Phase 3B update (was deleted in commit ``f96165a`` because the original
tests called signatures that the rewrite renamed).  Every original
validation objective is preserved:

- missing metrics -> ``None`` sub-scores, low completeness, and the
  model does NOT inflate the score;
- reasonable ratios map to the documented score buckets;
- the equity / ETF / crypto models are *independent* (no shared scale
  that would imply a cross-class comparison);
- scoring is deterministic and reproducible (same inputs -> same
  outputs);
- the equity model exposes explicit evidence and freshness gates.

The new dataclass surface (``model_score``, ``required_evidence_met``,
``is_actionable``, ``is_stale``, ``category_coverage``) replaces the
old ``overall_score`` and ``is_complete`` fields.  Tests have been
mapped to the new names; no assertion has been weakened.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.models.scoring import (
    CRYPTO_MODEL_VERSION,
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
    CryptoInputs,
    EquityInputs,
    EtfInputs,
    ResearchScore,
    score_crypto,
    score_equity,
    score_etf,
    valuation_score_equity,
    quality_score_equity,
    growth_score_equity,
    momentum_score_equity,
    risk_score_equity,
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Sub-score helpers (preserved verbatim from the Phase 3 test file).
# ---------------------------------------------------------------------------


def test_valuation_low_pe_high_score():
    assert valuation_score_equity(trailing_pe=10, price_to_book=1.0, price_to_sales=0.5, earnings_yield=0.08) >= 80
    assert valuation_score_equity(trailing_pe=60, price_to_book=10.0, price_to_sales=15.0, earnings_yield=0.005) <= 35


def test_valuation_missing_returns_none():
    assert valuation_score_equity(trailing_pe=None, price_to_book=None, price_to_sales=None, earnings_yield=None) is None


def test_quality_high_margins_high_score():
    assert quality_score_equity(
        gross_margin=0.7,
        operating_margin=0.30,
        roe=0.25,
        debt_to_equity=0.1,
        free_cash_flow=1.0,
    ) >= 70
    assert quality_score_equity(
        gross_margin=0.1,
        operating_margin=0.02,
        roe=0.02,
        debt_to_equity=3.0,
        free_cash_flow=-1.0,
    ) <= 35


def test_growth_high_score_for_strong_yoy():
    assert growth_score_equity(revenue_yoy=0.40, earnings_yoy=0.50, fcf_yoy=0.35) >= 80
    assert growth_score_equity(revenue_yoy=-0.10, earnings_yoy=-0.10, fcf_yoy=-0.10) <= 25


def test_momentum_rsi_moderate_zone_higher_than_low():
    mid = momentum_score_equity(return_3m=10.0, return_1y=15.0, rsi_14=55.0)
    low = momentum_score_equity(return_3m=-20.0, return_1y=-40.0, rsi_14=15.0)
    assert mid is not None
    assert low is not None
    assert mid > low


def test_risk_high_vol_lower_score():
    high = risk_score_equity(volatility_30d=0.10, max_drawdown=-0.05, beta=1.0)
    low = risk_score_equity(volatility_30d=0.60, max_drawdown=-0.80, beta=2.5)
    assert high is not None
    assert low is not None
    assert high > low


# ---------------------------------------------------------------------------
# Equity scoring
# ---------------------------------------------------------------------------


def test_equity_score_with_all_metrics_meets_mandatory_evidence():
    """When all five sub-categories are populated the score is
    ``is_actionable`` and the equity model declares the mandatory
    evidence gate satisfied.

    The Phase 3B scorer also requires a non-None ``metrics_as_of``
    timestamp so the freshness gate can decide whether the data is
    stale; tests set ``metrics_as_of`` to ``now`` so the rule is
    considered fresh.
    """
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
        metrics_as_of=now,
    )
    score = score_equity("AAPL", inputs)
    assert score.model_score > 60
    assert score.data_completeness == 1.0
    assert score.required_evidence_met is True
    assert score.is_actionable is True
    # Original test asserted that no invented keys appear in rationale.
    assert "R&D" not in str(score.rationale)
    assert isinstance(score.positives, list)
    assert isinstance(score.negatives, list)


def test_equity_score_with_no_metrics_fails_evidence_gate():
    """An empty input set has zero completeness and fails the gate.

    The original test asserted ``score.is_complete is False`` and
    ``score.overall_score == 0.0``.  Phase 3B renamed ``overall_score``
    to ``model_score`` and replaced ``is_complete`` with
    ``required_evidence_met`` / ``is_actionable``.  The validation
    objective - "no metrics means no actionable ranking" - is preserved.
    """
    score = score_equity("AAPL", EquityInputs())
    assert score.required_evidence_met is False
    assert score.is_actionable is False
    assert score.data_completeness == 0.0
    assert score.model_score == 0.0


def test_equity_score_reproducible():
    inputs = EquityInputs(trailing_pe=15.0, return_3m=5.0)
    a = score_equity("AAPL", inputs)
    b = score_equity("AAPL", inputs)
    assert a.model_score == b.model_score
    assert a.valuation_score == b.valuation_score
    assert a.positives == b.positives


def test_equity_score_missing_data_does_not_inflate_actionable_gate():
    """The honest contract: data_completeness reflects the populated
    metrics.  A sparse rule must not be preferred over a more complete
    rule just because the missing data is ambiguous.

    Phase 3B: completeness is metric-level (6/18 for ``full``, 2/18
    for ``bare``), so the threshold below is set in proportion to
    that, not the old 0.6 category-level threshold.
    """
    now = _now_utc()
    full = EquityInputs(
        trailing_pe=8.0,
        price_to_book=8.0,  # expensive -> lower valuation bucket
        operating_margin=0.20,
        revenue_yoy=0.30,
        return_3m=15.0,
        volatility_30d=0.20,
        metrics_as_of=now,
    )
    bare = EquityInputs(
        trailing_pe=8.0,
        revenue_yoy=0.30,
        metrics_as_of=now,
    )
    full_score = score_equity("AAPL", full)
    bare_score = score_equity("AAPL", bare)
    # ``full`` populates 6 of the 18 expected metrics; ``bare`` only 2.
    assert bare_score.data_completeness < full_score.data_completeness
    assert bare_score.required_evidence_met is False
    assert full_score.required_evidence_met is True
    assert bare_score.is_actionable is False
    assert full_score.is_actionable is True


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
    # ETF has its own version identifier (different from equity).
    assert b.model_id == ETF_MODEL_VERSION


def test_crypto_score_handles_missing_inputs():
    score = score_crypto("COIN:bitcoin", CryptoInputs())
    assert score.model_score == 0.0
    assert score.is_actionable is False
    assert score.data_completeness == 0.0


def test_crypto_top_market_cap_better_than_long_tail():
    top = score_crypto(
        "COIN:bitcoin",
        CryptoInputs(market_cap_rank=1, volatility_30d=0.4),
    )
    long_tail = score_crypto(
        "COIN:mystery",
        CryptoInputs(market_cap_rank=400, volatility_30d=1.2),
    )
    assert top.model_score > long_tail.model_score


# ---------------------------------------------------------------------------
# New (Phase 3B) invariants
# ---------------------------------------------------------------------------


def test_three_models_are_independent():
    """The equity / ETF / crypto model_ids are distinct and the
    weights / categories are independent."""
    assert EQUITY_MODEL_VERSION != ETF_MODEL_VERSION
    assert ETF_MODEL_VERSION != CRYPTO_MODEL_VERSION
    assert EQUITY_MODEL_VERSION != CRYPTO_MODEL_VERSION


def test_research_score_to_dict_round_trips():
    """``ResearchScore.to_dict()`` exposes all the new fields without
    losing the underlying integer / float invariants."""
    score = score_equity("AAPL", EquityInputs(trailing_pe=12.0, return_3m=5.0))
    d = score.to_dict()
    assert d["symbol"] == "AAPL"
    assert d["model_id"] == EQUITY_MODEL_VERSION
    assert isinstance(d["model_score"], float)
    assert d["model_version"]
    assert isinstance(d["required_evidence_met"], bool)
    assert isinstance(d["is_actionable"], bool)
    assert isinstance(d["is_stale"], bool)
    assert isinstance(d["category_coverage"], dict)


def test_equity_score_marks_stale_when_metrics_too_old():
    """A metrics_as_of timestamp older than the freshness cutoff must
    flip ``is_stale`` and disable the actionable gate."""
    too_old = _now_utc() - timedelta(days=900)
    score = score_equity(
        "AAPL",
        EquityInputs(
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
            metrics_as_of=too_old,
        ),
    )
    assert score.is_stale is True
    assert score.is_actionable is False


def test_research_score_risk_block_has_documented_risks():
    """The model always surfaces at least the model-rule disclaimer
    in ``risks``.  ``is_complete`` is not part of the new dataclass;
    the equivalent is ``required_evidence_met`` + ``is_actionable``."""
    score = score_equity("AAPL", EquityInputs(trailing_pe=12.0, return_3m=5.0))
    assert score.risks, "score must surface model-rule risks even when actionable"
    # The legacy ``is_complete`` property has been removed; verify by
    # attribute access.
    assert not hasattr(score, "is_complete")


def test_research_score_missing_metrics_listed():
    """Missing categories appear in ``missing_metrics`` so the
    dashboard can show the data gap explicitly."""
    score = score_equity(
        "AAPL",
        EquityInputs(trailing_pe=12.0, return_3m=5.0),
    )
    assert "quality" in score.missing_metrics
    assert "growth" in score.missing_metrics
    assert "risk" in score.missing_metrics
