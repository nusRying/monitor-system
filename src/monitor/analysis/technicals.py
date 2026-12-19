"""Lightweight technical-analysis helpers.

These are deliberately simple and self-contained so we don't pull in
``ta-lib`` or ``pandas-ta`` for a first phase. They are honest about
the formulas and emit NaN when there isn't enough history.
"""

from __future__ import annotations

from typing import Optional

import numpy as np
import pandas as pd


def simple_moving_average(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window=window, min_periods=window).mean()


def exponential_moving_average(series: pd.Series, window: int) -> pd.Series:
    return series.ewm(span=window, adjust=False).mean()


def relative_strength_index(series: pd.Series, window: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / window, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / window, adjust=False).mean()
    # When average loss is zero (pure uptrend) RSI should sit at 100,
    # not NaN. Substitute a tiny floor only inside the divisor.
    rs = avg_gain / avg_loss.where(avg_loss > 0, other=1e-12)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def percent_change(series: pd.Series, periods: int = 1) -> pd.Series:
    return series.pct_change(periods=periods) * 100.0


def rolling_volatility(series: pd.Series, window: int = 20) -> pd.Series:
    returns = series.pct_change()
    return returns.rolling(window=window, min_periods=window).std() * np.sqrt(window)


def summary_stats(df: pd.DataFrame) -> dict:
    """Return a compact, JSON-safe summary of a price history DataFrame."""
    if df.empty:
        return {
            "rows": 0,
            "start": None,
            "end": None,
            "first_close": None,
            "last_close": None,
            "return_pct": None,
            "sma_20": None,
            "sma_50": None,
            "rsi_14": None,
            "volatility_20": None,
        }
    closes = df["close"].astype(float)
    sma20 = simple_moving_average(closes, 20).iloc[-1]
    sma50 = simple_moving_average(closes, 50).iloc[-1] if len(closes) >= 50 else None
    rsi14 = relative_strength_index(closes, 14).iloc[-1]
    vol20 = rolling_volatility(closes, 20).iloc[-1] if len(closes) >= 20 else None

    first = float(closes.iloc[0])
    last = float(closes.iloc[-1])
    return_pct = ((last - first) / first * 100.0) if first else None

    def _fmt(x: Optional[float]) -> Optional[float]:
        if x is None or (isinstance(x, float) and np.isnan(x)):
            return None
        return float(x)

    return {
        "rows": int(len(df)),
        "start": df.index.min().isoformat() if hasattr(df.index.min(), "isoformat") else str(df.index.min()),
        "end": df.index.max().isoformat() if hasattr(df.index.max(), "isoformat") else str(df.index.max()),
        "first_close": _fmt(first),
        "last_close": _fmt(last),
        "return_pct": _fmt(return_pct),
        "sma_20": _fmt(sma20),
        "sma_50": _fmt(sma50),
        "rsi_14": _fmt(rsi14),
        "volatility_20": _fmt(vol20),
    }
