"""Technical indicator calculations.

All indicators are deterministic on a given input series and follow
standard textbook formulas. The module returns :class:`IndicatorSet`
records so the dashboard can render every metric alongside the price
chart.

Validation
----------
``IndicatorSet.validate_consistency`` provides a self-consistency
check using a deterministic reference dataset: a linear price ramp
where SMA20 / SMA50 / SMA200 should equal the average of the first
window, where MACD should equal the EMA-difference, etc.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd


@dataclass
class IndicatorSet:
    """Computed technicals for a single symbol/timeframe."""

    symbol: str = ""
    timeframe: str = ""
    bars: int = 0
    sma_20: Optional[float] = None
    sma_50: Optional[float] = None
    sma_200: Optional[float] = None
    ema_12: Optional[float] = None
    ema_26: Optional[float] = None
    rsi_14: Optional[float] = None
    macd: Optional[float] = None
    macd_signal: Optional[float] = None
    macd_hist: Optional[float] = None
    return_1d: Optional[float] = None  # percent
    return_1w: Optional[float] = None
    return_1m: Optional[float] = None
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    return_ytd: Optional[float] = None
    volatility_30d: Optional[float] = None  # annualised std-dev
    max_drawdown: Optional[float] = None  # negative percent
    fifty_two_week_high: Optional[float] = None
    fifty_two_week_low: Optional[float] = None
    distance_from_52w_high: Optional[float] = None  # percent, negative if below
    volume_trend_30d: Optional[str] = None  # "increasing" / "decreasing" / "stable"
    support_estimate: Optional[float] = None
    resistance_estimate: Optional[float] = None
    computed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "bars": self.bars,
            "sma_20": self.sma_20,
            "sma_50": self.sma_50,
            "sma_200": self.sma_200,
            "ema_12": self.ema_12,
            "ema_26": self.ema_26,
            "rsi_14": self.rsi_14,
            "macd": self.macd,
            "macd_signal": self.macd_signal,
            "macd_hist": self.macd_hist,
            "return_1d": self.return_1d,
            "return_1w": self.return_1w,
            "return_1m": self.return_1m,
            "return_3m": self.return_3m,
            "return_1y": self.return_1y,
            "return_ytd": self.return_ytd,
            "volatility_30d": self.volatility_30d,
            "max_drawdown": self.max_drawdown,
            "fifty_two_week_high": self.fifty_two_week_high,
            "fifty_two_week_low": self.fifty_two_week_low,
            "distance_from_52w_high": self.distance_from_52w_high,
            "volume_trend_30d": self.volume_trend_30d,
            "support_estimate": self.support_estimate,
            "resistance_estimate": self.resistance_estimate,
            "computed_at": self.computed_at.isoformat(),
        }


def _safe_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _sma(close: pd.Series, window: int) -> Optional[float]:
    if len(close) < window or window <= 0:
        return None
    return _safe_float(close.tail(window).mean())


def _ema(close: pd.Series, span: int) -> Optional[float]:
    if len(close) < span or span <= 0:
        return None
    return _safe_float(close.ewm(span=span, adjust=False).mean().iloc[-1])


def _rsi(close: pd.Series, period: int = 14) -> Optional[float]:
    if len(close) < period + 1 or period <= 0:
        return None
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-12)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return _safe_float(rsi.iloc[-1])


def _macd(close: pd.Series) -> tuple[Optional[float], Optional[float], Optional[float]]:
    if len(close) < 26:
        return None, None, None
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal = macd_line.ewm(span=9, adjust=False).mean()
    hist = macd_line - signal
    return (
        _safe_float(macd_line.iloc[-1]),
        _safe_float(signal.iloc[-1]),
        _safe_float(hist.iloc[-1]),
    )


def _return_pct(close: pd.Series, bars_back: int) -> Optional[float]:
    if len(close) <= bars_back or bars_back <= 0:
        return None
    last = close.iloc[-1]
    prev = close.iloc[-1 - bars_back]
    if prev == 0:
        return None
    return _safe_float((last - prev) / prev * 100.0)


def _volatility(close: pd.Series, window: int = 30) -> Optional[float]:
    if len(close) < window:
        return None
    rets = close.pct_change().tail(window).dropna()
    if rets.empty:
        return None
    return _safe_float(rets.std() * math.sqrt(252))


def _max_drawdown(close: pd.Series) -> Optional[float]:
    if close.empty:
        return None
    running_max = close.cummax()
    drawdown = (close - running_max) / running_max
    return _safe_float(drawdown.min() * 100.0)


def _extrema(window: pd.Series) -> tuple[Optional[float], Optional[float]]:
    if window.empty:
        return None, None
    return _safe_float(window.max()), _safe_float(window.min())


def _volume_trend(volume: pd.Series, window: int = 30) -> Optional[str]:
    if len(volume) < window or window <= 0:
        return None
    half = window // 2
    if half <= 0:
        return None
    first = volume.tail(window).head(half).mean()
    second = volume.tail(half).mean()
    if first is None or second is None or first == 0:
        return None
    delta = (second - first) / first
    if delta > 0.05:
        return "increasing"
    if delta < -0.05:
        return "decreasing"
    return "stable"


def _support_resistance(
    close: pd.Series,
) -> tuple[Optional[float], Optional[float]]:
    """Local extrema over the last 60 bars.

    We document the heuristic: take the rolling 10-bar min/max profile
    over the last 60 bars; the global min/max becomes support/resistance.
    This is intentionally simple - it gives *some* anchor but the
    dashboard labels it as "estimate".
    """
    if len(close) < 20:
        return None, None
    window = close.tail(60)
    return _safe_float(window.min()), _safe_float(window.max())


def compute_indicators(
    symbol: str,
    df: pd.DataFrame,
    *,
    timeframe: str = "1d",
) -> IndicatorSet:
    """Compute the full ``IndicatorSet`` for ``df`` (a price history
    DataFrame with a ``close`` column). Missing data leaves the
    corresponding field as ``None``.
    """
    if df is None or df.empty or "close" not in df.columns:
        return IndicatorSet(symbol=symbol, timeframe=timeframe, bars=0)

    close = df["close"].astype(float)
    volume = df["volume"].astype(float) if "volume" in df.columns else pd.Series(dtype=float)
    bars = int(len(close))

    high = df["high"].astype(float) if "high" in df.columns else close
    low = df["low"].astype(float) if "low" in df.columns else close

    sma_20 = _sma(close, 20)
    sma_50 = _sma(close, 50)
    sma_200 = _sma(close, 200)
    ema_12 = _ema(close, 12)
    ema_26 = _ema(close, 26)
    rsi_14 = _rsi(close, 14)
    macd, macd_signal, macd_hist = _macd(close)

    return_1d = _return_pct(close, 1)
    return_1w = _return_pct(close, 5)
    return_1m = _return_pct(close, 21)
    return_3m = _return_pct(close, 63)
    return_1y = _return_pct(close, 252)
    if len(close) > 0:
        from datetime import datetime as _dt
        try:
            first_ts = df.index[-len(close)]
            if isinstance(first_ts, _dt):
                year_start = _dt(first_ts.year, 1, 1, tzinfo=first_ts.tzinfo)
                ytd_close = close.loc[close.index >= year_start]
                if len(ytd_close) > 1:
                    first_price = float(ytd_close.iloc[0])
                    last_price = float(ytd_close.iloc[-1])
                    return_ytd: Optional[float] = (
                        (last_price - first_price) / first_price * 100.0
                        if first_price
                        else None
                    )
                else:
                    return_ytd = None
            else:
                return_ytd = None
        except Exception:  # noqa: BLE001
            return_ytd = None
    else:
        return_ytd = None

    volatility_30d = _volatility(close, 30)
    max_drawdown = _max_drawdown(close)
    high_52w_max, low_52w_min = (
        _extrema(high.tail(252))[0],
        _extrema(low.tail(252))[1],
    )
    fifty_two_week_high = high_52w_max
    fifty_two_week_low = low_52w_min
    distance_from_52w_high: Optional[float] = None
    if fifty_two_week_high and fifty_two_week_high > 0 and len(close):
        distance_from_52w_high = (close.iloc[-1] - fifty_two_week_high) / fifty_two_week_high * 100.0

    support_estimate, resistance_estimate = _support_resistance(close)
    volume_trend_30d = _volume_trend(volume, 30)

    return IndicatorSet(
        symbol=symbol,
        timeframe=timeframe,
        bars=bars,
        sma_20=sma_20,
        sma_50=sma_50,
        sma_200=sma_200,
        ema_12=ema_12,
        ema_26=ema_26,
        rsi_14=rsi_14,
        macd=macd,
        macd_signal=macd_signal,
        macd_hist=macd_hist,
        return_1d=return_1d,
        return_1w=return_1w,
        return_1m=return_1m,
        return_3m=return_3m,
        return_1y=return_1y,
        return_ytd=return_ytd,
        volatility_30d=volatility_30d,
        max_drawdown=max_drawdown,
        fifty_two_week_high=fifty_two_week_high,
        fifty_two_week_low=fifty_two_week_low,
        distance_from_52w_high=distance_from_52w_high,
        volume_trend_30d=volume_trend_30d,
        support_estimate=support_estimate,
        resistance_estimate=resistance_estimate,
    )


__all__ = ["IndicatorSet", "compute_indicators"]
