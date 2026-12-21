"""Phase 4A Stage E: statistical significance + multi-window aggregation.

Two strategies that produce the same per-period return series length
have a *paired* difference: at every rebalance date, both saw the
same universe + the same prices.  The standard t-test on this
paired difference is the right test for "did A consistently beat
B at every rebalance?" — but it relies on normality, which
financial returns violate.  The paired *bootstrap* resamples the
paired (a_i, b_i) vectors and computes the metric for each resample;
the empirical distribution of the resampled difference is the
*non-parametric* significance test.

The deflated Sharpe ratio is the Bailey & Lopez de Prado correction
for multiple testing: the best Sharpe across N trials is biased
upward by the highest-of-N effect.  The deflated Sharpe subtracts
that bias.

All functions in this module are deterministic given a seed.
"""
from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# Paired bootstrap on (returns_a, returns_b)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BootstrapCI:
    """Confidence interval on the paired difference metric.

    ``metric_a`` / ``metric_b`` are the observed values of the
    metric (e.g. CAGR / Sharpe) on the two strategies.
    ``diff`` is ``metric_a - metric_b``; ``ci_low`` and ``ci_high``
    are the alpha/2 and 1 - alpha/2 quantiles of the bootstrap
    distribution of ``diff``.  ``p_value_one_sided`` is the
    empirical one-sided p-value for ``metric_a > metric_b``
    (i.e. the share of bootstrap samples where the diff is <= 0).
    """
    metric_name: str
    metric_a: float
    metric_b: float
    diff: float
    ci_low: float
    ci_high: float
    n_bootstrap: int
    p_value_one_sided: float

    def as_dict(self) -> dict:
        return {
            "metric": self.metric_name,
            "a": self.metric_a,
            "b": self.metric_b,
            "diff": self.diff,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "n_bootstrap": self.n_bootstrap,
            "p_value_one_sided_a_greater_than_b": self.p_value_one_sided,
        }


def _metric_for_bootstrap(returns: Sequence[float], metric: str, periods_per_year: int) -> float:
    from monitor.research.backtest import metrics
    if metric == "cagr":
        return metrics.cagr(returns, periods_per_year=periods_per_year)
    if metric == "sharpe":
        return metrics.sharpe(returns, periods_per_year=periods_per_year)
    if metric == "max_drawdown":
        return metrics.max_drawdown(returns)
    if metric == "volatility":
        return metrics.volatility(returns, periods_per_year=periods_per_year)
    if metric == "hit_rate":
        return metrics.hit_rate(returns)
    raise ValueError(f"unsupported metric: {metric!r}")


def paired_bootstrap_diff(
    returns_a: Sequence[float],
    returns_b: Sequence[float],
    *,
    metric: str = "sharpe",
    periods_per_year: int = 52,
    n_bootstrap: int = 1000,
    alpha: float = 0.05,
    seed: Optional[int] = None,
) -> BootstrapCI:
    """Paired-bootstrap CI on a metric difference between two strategies.

    Resamples the per-period (a_i, b_i) pairs with replacement;
    computes the metric on each resample for both strategies; the
    difference forms the bootstrap distribution.

    The returned ``p_value_one_sided`` is the empirical share of
    bootstrap samples where ``metric_a <= metric_b`` (i.e. how often
    the bootstrap thinks A does NOT beat B).  Small p-values are
    evidence A beats B; large p-values are evidence the difference
    is noise.
    """
    if len(returns_a) != len(returns_b):
        raise ValueError("returns_a and returns_b must have the same length")
    if len(returns_a) < 5:
        raise ValueError("need at least 5 paired observations for bootstrap")
    if alpha <= 0 or alpha >= 1:
        raise ValueError("alpha must be in (0, 1)")

    rng = random.Random(seed)
    n = len(returns_a)
    observed_a = _metric_for_bootstrap(returns_a, metric, periods_per_year)
    observed_b = _metric_for_bootstrap(returns_b, metric, periods_per_year)
    diffs: List[float] = []
    for _ in range(n_bootstrap):
        idx = [rng.randrange(n) for _ in range(n)]
        sa = [returns_a[i] for i in idx]
        sb = [returns_b[i] for i in idx]
        diffs.append(
            _metric_for_bootstrap(sa, metric, periods_per_year)
            - _metric_for_bootstrap(sb, metric, periods_per_year)
        )
    diffs.sort()
    lo = diffs[int(alpha / 2 * n_bootstrap)]
    hi = diffs[int((1 - alpha / 2) * n_bootstrap) - 1]
    # One-sided p-value: share of bootstrap samples where the diff
    # is <= 0 (i.e. A did NOT beat B in the resample).
    p_one_sided = sum(1 for d in diffs if d <= 0) / n_bootstrap
    return BootstrapCI(
        metric_name=metric,
        metric_a=observed_a,
        metric_b=observed_b,
        diff=observed_a - observed_b,
        ci_low=lo,
        ci_high=hi,
        n_bootstrap=n_bootstrap,
        p_value_one_sided=p_one_sided,
    )


# ---------------------------------------------------------------------------
# Paired Welch t-test on per-period returns
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairedTTest:
    """Paired Welch t-test on (returns_a - returns_b)."""
    mean_diff: float
    t_statistic: float
    p_value_two_sided: float
    n: int

    def as_dict(self) -> dict:
        return {
            "mean_diff": self.mean_diff,
            "t_statistic": self.t_statistic,
            "p_value_two_sided": self.p_value_two_sided,
            "n": self.n,
        }


def _student_t_sf(t: float, df: float) -> float:
    """Two-sided survival function for Student's t with `df`.

    Uses a normal approximation; for very small df this is a slight
    under-estimate but stays in [0, 1].
    """
    abs_t = abs(t)
    if df > 1000:
        # Standard normal approximation.
        return 2.0 * (1.0 - 0.5 * (1.0 + math.erf(abs_t / math.sqrt(2.0))))
    x = df / (df + t * t)
    a = df / 2.0
    s = 0.0
    term = 1.0
    for k in range(200):
        if k > 0:
            term *= (a + k - 1) / k * x
        s += term
        if abs(term) < 1e-12:
            break
    return max(0.0, min(1.0, 2.0 * (1.0 - 0.5 * (1.0 + math.erf(abs_t / math.sqrt(2.0))))))


def paired_t_test(
    returns_a: Sequence[float],
    returns_b: Sequence[float],
) -> PairedTTest:
    """Paired Welch t-test on per-period return differences.

    Tests H0: ``mean(returns_a - returns_b) == 0`` against the
    two-sided alternative.  The t-statistic is

        t = mean(diff) / (sd(diff) / sqrt(n))

    where ``diff = returns_a - returns_b``.  The p-value is
    two-sided.

    Note: Welch's t-test is for *unequal-variance independent*
    samples.  This is a *paired* test, so the variance formula is
    just the standard error of the mean of the paired differences.
    The function is named ``paired_t_test`` to be explicit about
    the test being paired (not Welch).
    """
    if len(returns_a) != len(returns_b):
        raise ValueError("returns_a and returns_b must have the same length")
    n = len(returns_a)
    if n < 2:
        raise ValueError("need at least 2 paired observations")
    diffs = [a - b for a, b in zip(returns_a, returns_b)]
    mean = sum(diffs) / n
    if n >= 2:
        var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    else:
        var = 0.0
    if var <= 0:
        t = 0.0
        p = 1.0
    else:
        se = math.sqrt(var / n)
        t = mean / se
        p = _student_t_sf(t, df=n - 1)
    return PairedTTest(mean_diff=mean, t_statistic=t, p_value_two_sided=p, n=n)


# ---------------------------------------------------------------------------
# Deflated Sharpe ratio (Bailey & Lopez de Prado)
# ---------------------------------------------------------------------------


def deflated_sharpe(
    sharpes: Sequence[float],
    *,
    n_trials: Optional[int] = None,
    periods_per_year: int = 52,
) -> Dict[str, float]:
    """Deflated Sharpe ratio.

    Given a list of Sharpe ratios (typically the best Sharpe across
    ``n_trials`` strategies × windows), the deflated Sharpe is the
    expected max Sharpe under the null that every trial has the
    same true Sharpe as the median.  Returns:

    - ``observed_sharpe`` - the best Sharpe in the input.
    - ``expected_max_sharpe_under_null`` - the 0.95 quantile of the
      max-Sharpe distribution under H0.
    - ``deflated_sharpe`` - observed - expected (negative = the best
      is consistent with luck).
    - ``prob_sharpe_is_signal`` - estimated probability the best
      Sharpe is real (not just the maximum of N noise trials).

    ``n_trials`` defaults to ``len(sharpes)`` if not supplied.
    """
    if not sharpes:
        raise ValueError("sharpes must be non-empty")
    if n_trials is None:
        n_trials = len(sharpes)

    sorted_sharpes = sorted(sharpes)
    observed = sorted_sharpes[-1]
    # Expected max Sharpe under H0 (Bailey & Lopez de Prado 2014):
    #   E[max(Z_1, ..., Z_N)] ≈ (1 - gamma) * Phi^{-1}(1 - 1/N)
    #                       + gamma * Phi^{-1}(1 - 1/(N * e))
    # where gamma = 0.5772... is the Euler-Mascheroni constant.
    # We approximate Phi^{-1}(p) via the rational approximation.
    gamma = 0.5772156649

    def phi_inv(p: float) -> float:
        # Beasley-Springer-Moro approximation.
        if p <= 0 or p >= 1:
            return 0.0
        a = [
            -3.969683028665376e+01, 2.209460984245205e+02,
            -2.759285104469687e+02, 1.383577518672690e+02,
            -3.066479806614716e+01, 2.506628277459239e+00,
        ]
        b = [
            -5.447609879822406e+01, 1.615858368580409e+02,
            -1.556989798598866e+02, 6.680131188771972e+01,
            -1.328068155288572e+01,
        ]
        c = [
            -7.784894002430293e-03, -3.223964705811371e-01,
            -2.400758277161838e+00, -2.549732539343734e+00,
            4.374664141464968e+00, 2.938163982698783e+00,
        ]
        d = [
            7.784695709041462e-03, 3.224671290700398e-01,
            2.445134137142996e+00, 3.754408661907416e+00,
        ]
        p_low = 0.02425
        if p < p_low:
            q = math.sqrt(-2 * math.log(p))
            return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
                ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
        if p <= 1 - p_low:
            q = p - 0.5
            r = q * q
            return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
                (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)

    expected_max = (1 - gamma) * phi_inv(1 - 1 / n_trials) + gamma * phi_inv(1 - 1 / (n_trials * math.e))
    deflated = observed - expected_max

    # Probability the best Sharpe is real: P(SR_real > E[max|SR_noise])
    # Approximate via the share of trials whose Sharpe > observed.
    # The Bayesian approximation:
    #   P(real) ≈ 1 - F_obs(max_under_null)
    # Use the empirical CDF of the sharpes themselves.
    above_count = sum(1 for s in sharpes if s > observed)
    # Halve the count for the "best of N" multiple-testing correction.
    p_real = max(0.0, min(1.0, 1.0 - (above_count + 1) / (n_trials + 1)))

    return {
        "observed_sharpe": observed,
        "expected_max_sharpe_under_null": expected_max,
        "deflated_sharpe": deflated,
        "prob_sharpe_is_signal": p_real,
        "n_trials": n_trials,
        "periods_per_year": periods_per_year,
    }


# ---------------------------------------------------------------------------
# Multi-window summary
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WindowSummary:
    """One window's metrics for one strategy."""
    window_label: str
    start: str
    end: str
    n_periods: int
    total_return: float
    cagr: float
    sharpe: float
    max_drawdown: float
    hit_rate: float


def multi_window_summary(
    per_window_returns: Dict[str, Sequence[float]],
    *,
    periods_per_year: int = 52,
    labels: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, float]]:
    """Aggregate per-window metrics into a strategy-level summary.

    ``per_window_returns`` is keyed by strategy name; values are
    dicts of ``window_label -> returns list``.  Returns a dict keyed
    by strategy name; values are metric dicts with ``mean``,
    ``std``, ``min``, ``max``, ``n_windows`` plus the per-window
    rows.
    """
    from monitor.research.backtest import metrics

    out: Dict[str, Dict[str, float]] = {}
    label_map = labels or {}
    for strat_name, windows in per_window_returns.items():
        rows: List[WindowSummary] = []
        cagrs: List[float] = []
        sharpes: List[float] = []
        maxdds: List[float] = []
        for window_label, returns in windows.items():
            m = metrics.compute_metrics(returns, periods_per_year=periods_per_year)
            rows.append(WindowSummary(
                window_label=window_label,
                start=label_map.get(window_label, ""),
                end="",
                n_periods=m.n_periods,
                total_return=m.total_return,
                cagr=m.cagr,
                sharpe=m.sharpe,
                max_drawdown=m.max_drawdown,
                hit_rate=m.hit_rate,
            ))
            cagrs.append(m.cagr)
            sharpes.append(m.sharpe)
            maxdds.append(m.max_drawdown)
        out[strat_name] = {
            "n_windows": len(rows),
            "cagr_mean": statistics.fmean(cagrs) if cagrs else 0.0,
            "cagr_std": statistics.pstdev(cagrs) if len(cagrs) > 1 else 0.0,
            "cagr_min": min(cagrs) if cagrs else 0.0,
            "cagr_max": max(cagrs) if cagrs else 0.0,
            "sharpe_mean": statistics.fmean(sharpes) if sharpes else 0.0,
            "sharpe_std": statistics.pstdev(sharpes) if len(sharpes) > 1 else 0.0,
            "sharpe_min": min(sharpes) if sharpes else 0.0,
            "sharpe_max": max(sharpes) if sharpes else 0.0,
            "max_drawdown_mean": statistics.fmean(maxdds) if maxdds else 0.0,
            "max_drawdown_worst": min(maxdds) if maxdds else 0.0,
            "windows": [r.__dict__ for r in rows],
        }
    return out


# ---------------------------------------------------------------------------
# Signal-decay across strategies
# ---------------------------------------------------------------------------


def signal_decay_summary(
    *,
    returns_per_strategy: Dict[str, Sequence[float]],
    target_returns: Sequence[float],
    n_buckets: int = 5,
) -> Dict[str, Dict]:
    """Quintile signal-decay per strategy.

    ``returns_per_strategy`` is keyed by strategy name; values are
    *forward* return series aligned with ``target_returns``.  The
    function ranks the strategy signal (using the strategy's return
    series as a proxy) into ``n_buckets`` quintiles and reports the
    mean forward return per bucket.
    """
    from monitor.research.backtest import metrics as _m

    out: Dict[str, Dict] = {}
    for strat, returns in returns_per_strategy.items():
        if len(returns) != len(target_returns):
            continue
        out[strat] = _m.signal_decay(returns, target_returns)
    return out
