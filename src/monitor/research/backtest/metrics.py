"""Backtest performance metrics - pure functions over a returns series.

A ``returns`` series is a list (or 1-D numpy / pandas array) of
PERIOD returns (decimal, e.g. 0.01 for +1 %).  ``equity_curve`` is
the cumulative product of (1 + r) starting at 1.0.

All metrics are deterministic; tests assert exact arithmetic on
hand-built series so a refactor cannot silently change a number.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Sequence


@dataclass(frozen=True)
class PerformanceMetrics:
    """Bundle of standard backtest metrics.

    All values are decimal (Sharpe is unitless, CAGR / max_drawdown
    are decimal fractions, hit_rate is 0-1).
    """
    total_return: float
    cagr: float
    sharpe: float           # annualised, rf = 0
    max_drawdown: float     # negative number; -0.20 = -20 %
    volatility: float       # annualised
    n_periods: int
    hit_rate: float         # fraction of periods with r > 0
    best_period: float
    worst_period: float

    def as_dict(self) -> dict:
        return {
            "total_return": self.total_return,
            "cagr": self.cagr,
            "sharpe": self.sharpe,
            "max_drawdown": self.max_drawdown,
            "volatility": self.volatility,
            "n_periods": self.n_periods,
            "hit_rate": self.hit_rate,
            "best_period": self.best_period,
            "worst_period": self.worst_period,
        }


def equity_curve(returns: Sequence[float]) -> List[float]:
    """Cumulative product of ``1 + r``, starting at 1.0."""
    eq = [1.0]
    for r in returns:
        eq.append(eq[-1] * (1.0 + float(r)))
    return eq


def total_return(returns: Sequence[float]) -> float:
    eq = equity_curve(returns)
    return eq[-1] - 1.0 if eq else 0.0


def cagr(returns: Sequence[float], periods_per_year: int) -> float:
    """Compound annual growth rate.

    ``periods_per_year`` is the number of rebalances per year (52 for
    weekly, 252 for daily, 12 for monthly).  Returns 0.0 for empty
    inputs.
    """
    if not returns:
        return 0.0
    eq = equity_curve(returns)
    n = len(returns)
    final = eq[-1]
    if final <= 0:
        # Equity curve crossed zero; CAGR is undefined.  Return -1.0
        # so the caller can spot a blown-up backtest.
        return -1.0
    years = n / periods_per_year
    if years <= 0:
        return 0.0
    return final ** (1.0 / years) - 1.0


def max_drawdown(returns: Sequence[float]) -> float:
    """Largest peak-to-trough drawdown.  Returns a negative number
    (0 if no drawdown, e.g. monotonically rising equity curve)."""
    eq = equity_curve(returns)
    if len(eq) < 2:
        return 0.0
    peak = eq[0]
    worst = 0.0
    for x in eq[1:]:
        if x > peak:
            peak = x
        if peak > 0:
            dd = x / peak - 1.0
            if dd < worst:
                worst = dd
    return worst


def volatility(returns: Sequence[float], periods_per_year: int) -> float:
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(var * periods_per_year)


def sharpe(
    returns: Sequence[float],
    periods_per_year: int,
    *,
    risk_free_rate_per_period: float = 0.0,
) -> float:
    if len(returns) < 2:
        return 0.0
    excess = [r - risk_free_rate_per_period for r in returns]
    mean = sum(excess) / len(excess)
    var = sum((r - mean) ** 2 for r in excess) / (len(excess) - 1)
    if var <= 0:
        return 0.0
    return mean / math.sqrt(var) * math.sqrt(periods_per_year)


def hit_rate(returns: Sequence[float]) -> float:
    if not returns:
        return 0.0
    return sum(1 for r in returns if r > 0) / len(returns)


def best_period(returns: Sequence[float]) -> float:
    return max(returns) if returns else 0.0


def worst_period(returns: Sequence[float]) -> float:
    return min(returns) if returns else 0.0


def compute_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: int,
) -> PerformanceMetrics:
    """One-shot convenience: compute every metric and bundle them."""
    return PerformanceMetrics(
        total_return=total_return(returns),
        cagr=cagr(returns, periods_per_year=periods_per_year),
        sharpe=sharpe(returns, periods_per_year=periods_per_year),
        max_drawdown=max_drawdown(returns),
        volatility=volatility(returns, periods_per_year=periods_per_year),
        n_periods=len(returns),
        hit_rate=hit_rate(returns),
        best_period=best_period(returns),
        worst_period=worst_period(returns),
    )


# ---------------------------------------------------------------------------
# Signal-decay diagnostics
# ---------------------------------------------------------------------------


def signal_decay(
    signals: Sequence[float],
    fwd_returns: Sequence[float],
) -> dict:
    """Rank the ``signals`` series into quintiles and report the
    mean forward return for each bucket.

    ``signals`` and ``fwd_returns`` are aligned 1-to-1.  A signal at
    index ``i`` is paired with the realised return at index ``i``.
    Returns ``None`` if fewer than 5 observations.
    """
    if len(signals) != len(fwd_returns) or len(signals) < 5:
        return {"error": "insufficient data", "n": len(signals)}

    pairs = sorted(zip(signals, fwd_returns), key=lambda p: p[0])
    n = len(pairs)
    bucket_size = n // 5
    if bucket_size == 0:
        return {"error": "too few for quintiles", "n": n}
    buckets = []
    for q in range(5):
        start = q * bucket_size
        end = (q + 1) * bucket_size if q < 4 else n
        fwd = [fwd_returns_i for _, fwd_returns_i in pairs[start:end]]
        buckets.append({
            "quintile": q + 1,
            "signal_min": pairs[start][0],
            "signal_max": pairs[end - 1][0],
            "mean_fwd_return": sum(fwd) / len(fwd) if fwd else 0.0,
            "count": len(fwd),
        })
    return {"quintiles": buckets, "n": n}
