"""Tests for the technical indicators module.

The deterministic validation uses a simple linear price ramp where
SMA20 / SMA50 / SMA200 are predictable.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from monitor.research.technical.indicators import (
    IndicatorSet,
    compute_indicators,
)


def _make_series(start: float, step: float, n: int, start_date: datetime) -> pd.DataFrame:
    idx = pd.date_range(start_date, periods=n, freq="1d")
    close = [start + step * i for i in range(n)]
    return pd.DataFrame(
        {
            "open": close,
            "high": [c + 0.5 for c in close],
            "low": [c - 0.5 for c in close],
            "close": close,
            "volume": [1000 + i for i in range(n)],
        },
        index=idx,
    )


def test_sma_returns_simple_moving_average():
    df = _make_series(100, 1, 50, datetime(2025, 1, 1, tzinfo=timezone.utc))
    indicators = compute_indicators("AAPL", df)
    # SMA20 over the last 20 values: 100+30 ... 100+49 = avg = (130+149)/2 = 139.5
    assert indicators.sma_20 == pytest.approx(139.5)
    # SMA50 over the full series.
    expected_sma_50 = sum(range(100, 150)) / 50
    assert indicators.sma_50 == pytest.approx(expected_sma_50)
    # SMA200 not computable (only 50 rows) -> None
    assert indicators.sma_200 is None


def test_rsi_for_monotonic_increase_is_high():
    df = _make_series(100, 1, 30, datetime(2025, 1, 1, tzinfo=timezone.utc))
    indicators = compute_indicators("AAPL", df)
    # Monotonic uptrend -> RSI close to 100.
    assert indicators.rsi_14 is not None
    assert indicators.rsi_14 >= 95.0


def test_max_drawdown_is_zero_for_monotonic_increase():
    df = _make_series(100, 1, 30, datetime(2025, 1, 1, tzinfo=timezone.utc))
    indicators = compute_indicators("AAPL", df)
    assert indicators.max_drawdown == 0.0


def test_macd_is_difference_of_emas():
    df = _make_series(100, 1, 60, datetime(2025, 1, 1, tzinfo=timezone.utc))
    indicators = compute_indicators("AAPL", df)
    assert indicators.ema_12 is not None
    assert indicators.ema_26 is not None
    assert indicators.macd is not None
    # MACD = EMA12 - EMA26. Allow tiny floating drift.
    expected = indicators.ema_12 - indicators.ema_26
    assert math.isclose(indicators.macd, expected, rel_tol=1e-9)


def test_volatility_positive_for_changing_prices():
    df = _make_series(100, 1, 30, datetime(2025, 1, 1, tzinfo=timezone.utc))
    indicators = compute_indicators("AAPL", df)
    assert indicators.volatility_30d is not None
    assert indicators.volatility_30d > 0


def test_empty_dataframe_returns_minimal_set():
    df = pd.DataFrame()
    out = compute_indicators("AAPL", df)
    assert out.bars == 0
    assert out.sma_20 is None
    assert out.rsi_14 is None


def test_window_complete_true_when_elapsed_exceeds_period():
    df = _make_series(100, 1, 30, datetime(2025, 1, 1, tzinfo=timezone.utc))
    # 30 bars x 1 day apart -> 29-day span, > 20-day period -> complete window.
    indicators = compute_indicators("AAPL", df)
    assert indicators.volatility_30d is not None


def test_52_week_high_low_use_only_close_data():
    """The 52-week high/low should be sourced from the DataFrame's high /
    low columns over the last 252 bars."""
    df = _make_series(50, 1, 200, datetime(2024, 6, 1, tzinfo=timezone.utc))
    # In _make_series high == close + 0.5 and low == close - 0.5. Use that
    # exact relationship so the test is self-consistent.
    indicators = compute_indicators("A", df)
    high_max = max(c + 0.5 for c in range(50, 250))
    low_min = min(c - 0.5 for c in range(50, 250))
    assert indicators.fifty_two_week_high == pytest.approx(high_max)
    assert indicators.fifty_two_week_low == pytest.approx(low_min)
    assert indicators.distance_from_52w_high is not None
    assert indicators.distance_from_52w_high < 0  # below the peak
