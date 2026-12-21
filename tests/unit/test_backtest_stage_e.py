"""Tests for the Stage E statistical primitives.

Tests use hand-built series with KNOWN mean / variance / metric so a
refactor cannot silently break a number.  Bootstraps are seeded.
"""
from __future__ import annotations

import math
import random

import pytest

from monitor.research.backtest import stats


# ---------------------------------------------------------------------------
# Paired bootstrap
# ---------------------------------------------------------------------------


def test_paired_bootstrap_diff_observed_value_hand_built():
    """A has positive returns with variance; B is zero - Sharpe A > B."""
    rng = random.Random(42)
    a = [rng.gauss(0.01, 0.02) for _ in range(100)]
    b = [0.0] * 100
    ci = stats.paired_bootstrap_diff(
        a, b, metric="sharpe", n_bootstrap=200, seed=42,
    )
    assert ci.metric_a > 0
    assert ci.metric_b == 0.0
    assert ci.diff > 0
    assert ci.ci_low > 0


def test_paired_bootstrap_diff_identical_series_have_zero_diff():
    """When A and B are identical, the diff distribution is centred at 0."""
    a = [0.01, -0.02, 0.03, 0.0, -0.01, 0.02]
    b = list(a)
    ci = stats.paired_bootstrap_diff(
        a, b, metric="sharpe", n_bootstrap=200, seed=42,
    )
    assert ci.diff == pytest.approx(0.0, abs=1e-9)
    # p-value is approximately 1 (no evidence A > B).
    assert ci.p_value_one_sided >= 0.95


def test_paired_bootstrap_supports_multiple_metrics():
    rng = random.Random(42)
    a = [rng.gauss(0.01, 0.02) for _ in range(50)]
    b = [0.0] * 50
    for metric in ("sharpe", "cagr", "volatility", "max_drawdown", "hit_rate"):
        ci = stats.paired_bootstrap_diff(
            a, b, metric=metric, n_bootstrap=100, seed=42,
        )
        assert math.isfinite(ci.diff)


def test_paired_bootstrap_rejects_unknown_metric():
    with pytest.raises(ValueError):
        stats.paired_bootstrap_diff(
            [0.01] * 10, [0.0] * 10, metric="bogus", n_bootstrap=10, seed=1,
        )


def test_paired_bootstrap_rejects_mismatched_lengths():
    with pytest.raises(ValueError):
        stats.paired_bootstrap_diff([0.01] * 10, [0.0] * 5, seed=1)


def test_paired_bootstrap_rejects_too_few_observations():
    with pytest.raises(ValueError):
        stats.paired_bootstrap_diff([0.01] * 3, [0.0] * 3, seed=1)


# ---------------------------------------------------------------------------
# Paired t-test
# ---------------------------------------------------------------------------


def test_paired_t_test_clear_difference_significant():
    """A has +0.01 every period with some variance; B is zero.  t should
    be large, p-value ~0."""
    rng = random.Random(42)
    a = [rng.gauss(0.01, 0.02) for _ in range(100)]
    b = [0.0] * 100
    res = stats.paired_t_test(a, b)
    assert res.mean_diff > 0
    assert res.t_statistic > 5
    assert res.p_value_two_sided < 1e-3


def test_paired_t_test_identical_series_no_diff():
    a = [0.01, -0.02, 0.03, -0.01, 0.02, 0.0, -0.005]
    res = stats.paired_t_test(a, list(a))
    assert res.mean_diff == pytest.approx(0.0, abs=1e-12)
    # t is 0 or undefined; p must be exactly 1.
    assert res.p_value_two_sided == 1.0


def test_paired_t_test_mismatched_lengths():
    with pytest.raises(ValueError):
        stats.paired_t_test([0.01] * 5, [0.0] * 4)


# ---------------------------------------------------------------------------
# Deflated Sharpe
# ---------------------------------------------------------------------------


def test_deflated_sharpe_obvious_signal_positive():
    """A series of 3.0 Sharpes is unambiguously above the null."""
    res = stats.deflated_sharpe([3.0, 0.5, 0.5], n_trials=3)
    assert res["observed_sharpe"] == 3.0
    assert res["deflated_sharpe"] > 0
    # Probability of signal is high (best of 3 is 3.0).
    assert res["prob_sharpe_is_signal"] > 0.5


def test_deflated_sharpe_all_zero():
    """All-zero Sharpes give zero deflation."""
    res = stats.deflated_sharpe([0.0, 0.0, 0.0], n_trials=3)
    assert res["observed_sharpe"] == 0.0
    assert res["deflated_sharpe"] <= 0


def test_deflated_sharpe_handles_empty():
    with pytest.raises(ValueError):
        stats.deflated_sharpe([])


def test_deflated_sharpe_n_trials_default():
    """``n_trials`` defaults to ``len(sharpes)``."""
    res = stats.deflated_sharpe([1.0, 0.5, 0.2])
    assert res["n_trials"] == 3


# ---------------------------------------------------------------------------
# Multi-window summary
# ---------------------------------------------------------------------------


def test_multi_window_summary_aggregates_across_windows():
    per_window = {
        "TopKByScore": {
            "w1": [0.01] * 20,
            "w2": [0.02] * 20,
        },
        "BuyAndHold": {
            "w1": [0.005] * 20,
            "w2": [0.015] * 20,
        },
    }
    summary = stats.multi_window_summary(per_window, periods_per_year=52)
    assert set(summary) == {"TopKByScore", "BuyAndHold"}
    tk = summary["TopKByScore"]
    assert tk["n_windows"] == 2
    assert tk["cagr_mean"] > 0
    assert tk["sharpe_mean"] == tk["sharpe_min"]
    assert len(tk["windows"]) == 2


def test_multi_window_summary_one_window():
    per_window = {"A": {"only": [0.01] * 10}}
    summary = stats.multi_window_summary(per_window, periods_per_year=52)
    assert summary["A"]["n_windows"] == 1
    assert summary["A"]["cagr_std"] == 0.0


# ---------------------------------------------------------------------------
# Signal decay summary
# ---------------------------------------------------------------------------


def test_signal_decay_summary_per_strategy():
    res = stats.signal_decay_summary(
        returns_per_strategy={
            "A": [0.0, 0.01, 0.02, 0.03, 0.05],
            "B": [0.05, 0.03, 0.02, 0.01, 0.0],
        },
        target_returns=[0.0, 0.01, 0.02, 0.03, 0.05],
    )
    assert set(res) == {"A", "B"}
    # A is monotonically increasing -> lowest quintile = 0.0,
    # highest quintile = 0.05.
    assert res["A"]["quintiles"][0]["mean_fwd_return"] == pytest.approx(0.0)
    assert res["A"]["quintiles"][-1]["mean_fwd_return"] == pytest.approx(0.05)
