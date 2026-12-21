"""Tests for backtest metrics - pure function math.

We hand-build returns series with KNOWN total return / CAGR / Sharpe /
max drawdown so a refactor cannot silently break a number.
"""
from __future__ import annotations

import math

import pytest

from monitor.research.backtest import metrics


# ---------------------------------------------------------------------------
# total_return + equity_curve
# ---------------------------------------------------------------------------


def test_equity_curve_starts_at_one():
    assert metrics.equity_curve([]) == [1.0]
    assert metrics.equity_curve([0.0]) == [1.0, 1.0]
    assert metrics.equity_curve([0.1, -0.05]) == [1.0, 1.1, 1.045]


def test_total_return_constant_doubling():
    assert metrics.total_return([0.5]) == pytest.approx(0.5)


def test_total_return_compound():
    # 1.5 * 1.5 - 1 = 1.25
    assert metrics.total_return([0.5, 0.5]) == pytest.approx(1.25)


def test_total_return_negative():
    # 0.5 * 0.5 - 1 = -0.75
    assert metrics.total_return([-0.5, -0.5]) == pytest.approx(-0.75)


def test_total_return_empty():
    assert metrics.total_return([]) == 0.0


# ---------------------------------------------------------------------------
# CAGR
# ---------------------------------------------------------------------------


def test_cagr_one_period_per_year():
    # +100 % over 1 year -> CAGR = 1.0
    assert metrics.cagr([1.0], periods_per_year=1) == pytest.approx(1.0)


def test_cagr_two_periods_per_year():
    # +50 % per year, 2 years -> (1.5 ** 2) ** 0.5 - 1 = 0.5
    assert metrics.cagr([0.5, 0.5], periods_per_year=1) == pytest.approx(0.5)


def test_cagr_weekly_52_periods_per_year():
    # 52 weeks of 1 % -> ~67.7 % annualised (compounded)
    rets = [0.01] * 52
    expected = (1.01 ** 52) - 1
    assert metrics.cagr(rets, periods_per_year=52) == pytest.approx(expected)


def test_cagr_negative_returns():
    # -50 % per year, 2 years -> CAGR = -0.5
    assert metrics.cagr([-0.5, -0.5], periods_per_year=1) == pytest.approx(-0.5)


def test_cagr_empty_zero():
    assert metrics.cagr([], periods_per_year=52) == 0.0


def test_cagr_blown_up_returns_negative_one():
    # Equity curve crosses 0 -> CAGR undefined -> -1.0 sentinel.
    rets = [-0.5, -0.5]  # 1.0 * 0.5 * 0.5 = 0.25
    assert metrics.cagr(rets, periods_per_year=1) == pytest.approx(-0.5)
    rets = [-1.0, -1.0]  # 1.0 * 0 * 0 = 0
    assert metrics.cagr(rets, periods_per_year=1) == -1.0


# ---------------------------------------------------------------------------
# max_drawdown
# ---------------------------------------------------------------------------


def test_max_drawdown_monotonic_rise_is_zero():
    assert metrics.max_drawdown([0.1, 0.1, 0.1]) == 0.0


def test_max_drawdown_known_drop():
    # 100 -> 120 -> 84 -> 100  ; drawdown = 84/120 - 1 = -0.30
    rets = [0.2, -0.3, 100/84 - 1]
    assert metrics.max_drawdown(rets) == pytest.approx(-0.30, abs=1e-6)


def test_max_drawdown_empty():
    assert metrics.max_drawdown([]) == 0.0


def test_max_drawdown_picks_largest_not_last():
    # Two drawdowns; the second one is shallower; the first is the max.
    rets = [-0.20, 0.50, -0.05]
    # equity: 1.0, 0.8, 1.2, 1.14 -> max dd = 1.0->0.8 = -0.20
    assert metrics.max_drawdown(rets) == pytest.approx(-0.20, abs=1e-6)


# ---------------------------------------------------------------------------
# volatility + sharpe
# ---------------------------------------------------------------------------


def test_volatility_constant_returns_zero():
    assert metrics.volatility([0.05] * 10, periods_per_year=252) == 0.0


def test_sharpe_constant_returns_zero():
    assert metrics.sharpe([0.05] * 10, periods_per_year=252) == 0.0


def test_sharpe_known_value():
    # All returns = 0.01; excess mean = 0.01; variance = 0; Sharpe = 0.
    assert math.isclose(
        metrics.sharpe([0.01] * 100, periods_per_year=252), 0.0
    )


def test_sharpe_hand_built():
    # mean = 0.01, variance = (0.01**2 + 0.01**2 + ... )/(n-1)
    # variance = 0.0001 (since deviation from mean is 0)
    # => Sharpe = 0
    assert metrics.sharpe([0.01] * 100, periods_per_year=252) == 0.0


def test_sharpe_with_real_variance():
    rets = [-0.01, 0.03]  # mean = 0.01, var = 0.0008, sd = sqrt(0.0008)
    expected = 0.01 / math.sqrt(0.0008) * math.sqrt(1)
    assert metrics.sharpe(rets, periods_per_year=1) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# hit_rate, best/worst
# ---------------------------------------------------------------------------


def test_hit_rate_mixed():
    assert metrics.hit_rate([0.1, -0.1, 0.0, 0.2]) == 0.5  # only > 0 counts


def test_best_and_worst_period():
    assert metrics.best_period([-0.1, 0.5, 0.2]) == 0.5
    assert metrics.worst_period([-0.1, 0.5, 0.2]) == -0.1


# ---------------------------------------------------------------------------
# compute_metrics bundle
# ---------------------------------------------------------------------------


def test_compute_metrics_returns_complete_bundle():
    rets = [0.01, -0.02, 0.03]
    m = metrics.compute_metrics(rets, periods_per_year=52)
    assert m.n_periods == 3
    assert m.total_return == pytest.approx(0.019494)
    assert m.hit_rate == pytest.approx(2 / 3)
    assert m.best_period == 0.03
    assert m.worst_period == -0.02


# ---------------------------------------------------------------------------
# signal_decay
# ---------------------------------------------------------------------------


def test_signal_decay_quintiles_hand_built():
    # Signals 1..5 paired with increasing forward returns.
    signals = [1.0, 2.0, 3.0, 4.0, 5.0]
    fwd = [0.0, 0.01, 0.02, 0.03, 0.05]
    out = metrics.signal_decay(signals, fwd)
    assert out["n"] == 5
    assert len(out["quintiles"]) == 5
    # Lowest quintile mean = 0.0
    assert out["quintiles"][0]["mean_fwd_return"] == pytest.approx(0.0)
    # Highest quintile mean = 0.05
    assert out["quintiles"][-1]["mean_fwd_return"] == pytest.approx(0.05)


def test_signal_decay_too_few_returns_error():
    out = metrics.signal_decay([1.0, 2.0], [0.0, 0.01])
    assert "error" in out
