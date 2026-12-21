"""Backtest signal generation.

A signal is a per-asset score computed at a given ``as_of`` date
using ONLY observations whose availability timestamp is ``<= as_of``.
The signal respects Stage A's point-in-time invariant: bars,
filings, and corporate actions later than ``as_of`` are NEVER used.

The signal layer wraps the historical store's ``get_*_as_of``
helpers; it does NOT call the live providers.  Strategy
implementations live in :mod:`strategies`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from monitor.research.historical import local_store


@dataclass(frozen=True)
class ScoredSymbol:
    """One symbol's score at a specific ``as_of`` date."""
    symbol: str
    asset_kind: str
    score: float
    as_of: datetime
    detail: Dict[str, float]


@dataclass(frozen=True)
class SignalResult:
    """Output of a signal generator at one rebalance date."""
    as_of: datetime
    scored: List[ScoredSymbol]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bars_as_df(bars: Sequence[Tuple]) -> pd.DataFrame:
    """Convert ``(ts, o, h, l, c, v, adj_close)`` tuples into a
    DataFrame indexed by timestamp."""
    if not bars:
        return pd.DataFrame(
            columns=["open", "high", "low", "close", "volume", "adj_close"]
        ).set_index(pd.DatetimeIndex([], name="timestamp"))
    rows = []
    for ts, o, h, l, c, v, adj in bars:
        rows.append({
            "timestamp": pd.Timestamp(ts),
            "open": o, "high": h, "low": l, "close": c,
            "volume": v, "adj_close": adj,
        })
    df = pd.DataFrame(rows).set_index("timestamp").sort_index()
    return df


def _latest_close_at_or_before(bars: Sequence[Tuple], as_of: datetime) -> Optional[float]:
    """Return the latest close whose timestamp is <= as_of."""
    if not bars:
        return None
    last = None
    for bar in bars:
        ts = bar[0]
        # bar[4] is close
        if ts <= as_of.isoformat():
            last = bar[4]
    return last


def _return_over_window(bars: Sequence[Tuple], as_of: datetime, window_days: int) -> Optional[float]:
    """Return over ``[as_of - window_days, as_of]`` measured from
    the close at the start to the close at the end.  Returns None
    when either boundary is missing."""
    if not bars:
        return None
    target_end = pd.Timestamp(as_of).normalize()
    target_start = target_end - pd.Timedelta(days=window_days)
    start_close = None
    end_close = None
    for bar in bars:
        ts = pd.Timestamp(bar[0])
        if ts <= target_start:
            start_close = bar[4]
        if ts <= target_end:
            end_close = bar[4]
    if start_close is None or end_close is None or start_close <= 0:
        return None
    return end_close / start_close - 1.0


def _daily_log_returns(bars: Sequence[Tuple], as_of: datetime, window_days: int) -> Optional[List[float]]:
    """Per-bar log-return series over ``[as_of - window_days, as_of]``.

    Returns ``None`` when fewer than 2 bars are available in the window.
    """
    if not bars or len(bars) < 2:
        return None
    target_end = pd.Timestamp(as_of).normalize()
    target_start = target_end - pd.Timedelta(days=window_days)
    closes = []
    for bar in bars:
        ts = pd.Timestamp(bar[0])
        if target_start <= ts <= target_end:
            closes.append(float(bar[4]))
    if len(closes) < 2:
        return None
    import math as _m
    out = []
    for i in range(1, len(closes)):
        if closes[i - 1] <= 0:
            continue
        out.append(_m.log(closes[i] / closes[i - 1]))
    return out


# ---------------------------------------------------------------------------
# Built-in signal primitives
# ---------------------------------------------------------------------------


def momentum_3m_return(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
) -> Optional[float]:
    """3-month price return computed only from bars with timestamp <= as_of."""
    bars = local_store.get_ohlcv_as_of(
        asset_kind=asset_kind, asset=asset, as_of=as_of
    )
    return _return_over_window(bars, as_of, window_days=90)


def momentum_12m_return(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
) -> Optional[float]:
    """12-month price return computed only from bars with timestamp <= as_of."""
    bars = local_store.get_ohlcv_as_of(
        asset_kind=asset_kind, asset=asset, as_of=as_of
    )
    return _return_over_window(bars, as_of, window_days=365)


def latest_price(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
) -> Optional[float]:
    """The latest close at or before ``as_of``.  None when no bars."""
    bars = local_store.get_ohlcv_as_of(
        asset_kind=asset_kind, asset=asset, as_of=as_of
    )
    return _latest_close_at_or_before(bars, as_of)


def count_filings_as_of(
    *,
    asset: str,
    as_of: datetime,
    concept: str = "Revenues",
) -> int:
    """Number of SEC filings for ``concept`` published at or before ``as_of``."""
    rows = local_store.get_fundamentals_as_of(
        asset=asset, as_of=as_of, concept=concept,
    )
    seen_periods = set()
    for _concept_v, period_end, _filed_at, _value, _unit, _frame, _source, _ds in rows:
        seen_periods.add(period_end)
    return len(seen_periods)


def volatility_over_window(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
    window_days: int = 30,
) -> Optional[float]:
    """Sample standard deviation of per-bar log-returns over
    ``[as_of - window_days, as_of]``.

    Returns ``None`` when the window has fewer than 2 bars.  This
    is the input the :class:`RiskParity` strategy ranks by.
    """
    bars = local_store.get_ohlcv_as_of(
        asset_kind=asset_kind, asset=asset, as_of=as_of,
    )
    rets = _daily_log_returns(bars, as_of, window_days=window_days)
    if rets is None or len(rets) < 2:
        return None
    import math as _m
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return _m.sqrt(var)
