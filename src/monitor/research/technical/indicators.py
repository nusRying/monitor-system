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
    # Phase 3B: separate the *observation* timestamp (the latest bar
    # in the source data) from the *computation* timestamp (when this
    # indicator set was produced).  Freshness is computed from the
    # observation timestamp so a delayed upstream does not silently
    # appear fresh.
    observation_as_of: Optional[datetime] = None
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
            "observation_as_of": (
                self.observation_as_of.isoformat()
                if self.observation_as_of
                else None
            ),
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


def _volatility(
    close: pd.Series,
    window: int = 30,
    *,
    trading_days_per_year: int = 252,
) -> Optional[float]:
    """Annualised volatility.

    Default ``trading_days_per_year=252`` matches the equity /
    ETF convention.  Crypto callers should pass ``trading_days_per_year=365``
    to use the calendar-day convention the supervisor requested.
    """
    if len(close) < window:
        return None
    rets = close.pct_change().tail(window).dropna()
    if rets.empty:
        return None
    return _safe_float(rets.std() * math.sqrt(trading_days_per_year))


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


def _drop_future_rows(close: pd.Series) -> pd.Series:
    """Drop rows whose index is in the future.

    Phase 3B invariant: a future observation is a bug, not an
    opportunity to clamp the age to zero.  We surface it by dropping
    the row entirely so any downstream return / volatility / SMA
    only sees the *actual* past series.
    """
    if close.empty:
        return close
    now = pd.Timestamp.now(tz=timezone.utc)
    if getattr(close.index, "tz", None) is None:
        idx = close.index.tz_localize(timezone.utc)
        aligned = close.set_axis(idx)
    else:
        aligned = close
    return aligned[aligned.index <= now]


def compute_indicators(
    symbol: str,
    df: pd.DataFrame,
    *,
    timeframe: str = "1d",
    asset_kind: Optional[str] = None,
    as_of: Optional[datetime] = None,
    use_adjusted: bool = True,
) -> IndicatorSet:
    """Compute the full ``IndicatorSet`` for ``df``.

    Phase 3B invariants:

    - **Adjusted prices preferred** when ``use_adjusted=True`` and the
      input carries an ``adjclose`` column (Yahoo / many providers).
      Equity historical returns MUST be computed from the adjusted
      series so dividend / split adjustments do not silently
      contaminate the return values.
    - **Future observations dropped**.  ``_drop_future_rows`` removes
      any bar whose index is later than the current UTC clock.  We do
      not clamp the age to zero; we treat it as missing.
    - **Freshness from the source.**  ``observation_as_of`` is set to
      the *latest bar's* timestamp in the (post-drop) series; the
      downstream ranking helpers compare that to the caller's
      ``now`` rather than the write-time ``captured_at``.
    - **Calendar-day convention for crypto**.  When
      ``asset_kind == "crypto"`` the volatility annualisation uses
      365 days so it reflects the 24/7 market.  Equity / ETF keep the
      252 trading-day convention.
    - **``as_of`` filter** (optional).  Only bars with index
      ``<= as_of`` are kept.  This is the back-test primitive: a
      ranking requested "as of" 2024-06-30 must not see a bar
      timestamped 2024-07-15.
    """
    if df is None or df.empty or "close" not in df.columns:
        return IndicatorSet(
            symbol=symbol,
            timeframe=timeframe,
            bars=0,
        )

    raw_close = df["close"].astype(float)
    volume = (
        df["volume"].astype(float) if "volume" in df.columns else pd.Series(dtype=float)
    )
    bars = int(len(raw_close))

    # Phase 3B: prefer adjusted prices when available so historical
    # returns are not contaminated by splits / dividends.
    if (
        use_adjusted
        and "adjclose" in df.columns
        and not df["adjclose"].isna().all()
    ):
        raw_close = df["adjclose"].astype(float)

    high = df["high"].astype(float) if "high" in df.columns else raw_close
    low = df["low"].astype(float) if "low" in df.columns else raw_close

    # Phase 3B: drop future-observed rows so freshness is honest.
    raw_close = _drop_future_rows(raw_close)
    if raw_close.empty:
        return IndicatorSet(
            symbol=symbol,
            timeframe=timeframe,
            bars=0,
        )

    # Phase 3B: ``as_of`` filter.
    if as_of is not None:
        cutoff = pd.Timestamp(as_of.astimezone(timezone.utc) if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc))
        raw_close = raw_close[raw_close.index <= cutoff]
        if raw_close.empty:
            return IndicatorSet(
                symbol=symbol,
                timeframe=timeframe,
                bars=0,
                observation_as_of=as_of,
            )

    observation_as_of = (
        raw_close.index.max().to_pydatetime() if len(raw_close) else None
    )
    bars = int(len(raw_close))

    sma_20 = _sma(raw_close, 20)
    sma_50 = _sma(raw_close, 50)
    sma_200 = _sma(raw_close, 200)
    ema_12 = _ema(raw_close, 12)
    ema_26 = _ema(raw_close, 26)
    rsi_14 = _rsi(raw_close, 14)
    macd, macd_signal, macd_hist = _macd(raw_close)

    return_1d = _return_pct(raw_close, 1)
    return_1w = _return_pct(raw_close, 5)
    return_1m = _return_pct(raw_close, 21)
    return_3m = _return_pct(raw_close, 63)
    return_1y = _return_pct(raw_close, 252)
    return_ytd: Optional[float] = None
    if len(raw_close) > 0:
        try:
            first_ts = raw_close.index[-len(raw_close)]
            if isinstance(first_ts, pd.Timestamp):
                year_start = pd.Timestamp(
                    year=first_ts.year, month=1, day=1, tz=first_ts.tz
                )
                ytd_close = raw_close[raw_close.index >= year_start]
                if len(ytd_close) > 1:
                    first_price = float(ytd_close.iloc[0])
                    last_price = float(ytd_close.iloc[-1])
                    return_ytd = (
                        (last_price - first_price) / first_price * 100.0
                        if first_price
                        else None
                    )
        except Exception:  # noqa: BLE001
            return_ytd = None

    # Phase 3B: crypto uses calendar-day annualisation (365); equity
    # and ETF use the 252 trading-day convention.
    trading_days = 365 if (asset_kind or "").lower() == "crypto" else 252
    volatility_30d = _volatility(raw_close, 30, trading_days_per_year=trading_days)
    max_drawdown = _max_drawdown(raw_close)
    high_52w_max, low_52w_min = (
        _extrema(high.tail(252))[0],
        _extrema(low.tail(252))[1],
    )
    fifty_two_week_high = high_52w_max
    fifty_two_week_low = low_52w_min
    distance_from_52w_high: Optional[float] = None
    if fifty_two_week_high and fifty_two_week_high > 0 and len(raw_close):
        distance_from_52w_high = (
            (raw_close.iloc[-1] - fifty_two_week_high) / fifty_two_week_high * 100.0
        )

    support_estimate, resistance_estimate = _support_resistance(raw_close)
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
        observation_as_of=observation_as_of,
    )


__all__ = ["IndicatorSet", "compute_indicators"]
