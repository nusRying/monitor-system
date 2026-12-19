"""Regression tests for look-ahead bias in the research pipeline.

The supervisor specifically called out "prevention of look-ahead bias
in historical analysis". The technical indicators module must use
*only* data available at or before the evaluation timestamp, never the
future.

We can't test the full pipeline (it's online-only), but we can test
that IndicatorSet does not mutate the input frame, that
``compute_indicators`` is deterministic given the same input, and
that the percent-change alert engine never peeks ahead.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from monitor.core.alerts import evaluate_alerts
from monitor.core.types import AssetKind
from monitor.providers.base import Quote
from monitor.research.technical.indicators import compute_indicators
from monitor.storage import database as db


def test_indicators_does_not_mutate_input():
    df = pd.DataFrame(
        {
            "open": [10] * 30,
            "high": [11] * 30,
            "low": [9] * 30,
            "close": list(range(100, 130)),
            "volume": [1000] * 30,
        },
        index=pd.date_range("2025-01-01", periods=30, freq="1d"),
    )
    before = df.copy(deep=True)
    compute_indicators("AAPL", df)
    assert df.equals(before)


def test_indicators_deterministic_for_same_input():
    df = pd.DataFrame(
        {
            "open": list(range(100, 200)),
            "high": list(range(101, 201)),
            "low": list(range(99, 199)),
            "close": list(range(100, 200)),
            "volume": [1000] * 100,
        },
        index=pd.date_range("2025-01-01", periods=100, freq="1d"),
    )
    a = compute_indicators("AAPL", df)
    b = compute_indicators("AAPL", df)
    assert a.sma_20 == b.sma_20
    assert a.sma_50 == b.sma_50
    assert a.rsi_14 == b.rsi_14
    assert a.macd == b.macd


def test_alert_engine_uses_only_past_observations():
    """The percent_change rule must NOT pick an observation from the
    future as the baseline, even if such an observation accidentally
    exists in the table."""
    db.add_to_watchlist("AHEAD", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Inject a future observation. The engine must ignore it.
    db.record_price_observation(
        Quote(
            symbol="AHEAD",
            asset_kind=AssetKind.STOCK,
            price=10000.0,
            currency="USD",
            timestamp=now + timedelta(hours=1),  # future
            source="fake",
            data_kind="live",
        )
    )
    # And a present one.
    db.record_price_observation(
        Quote(
            symbol="AHEAD",
            asset_kind=AssetKind.STOCK,
            price=100.0,
            currency="USD",
            timestamp=now - timedelta(minutes=5),
            source="fake",
            data_kind="live",
        )
    )
    db.create_alert(
        "AHEAD",
        name="pump",
        kind="percent_change",
        threshold=50.0,
        direction="up",
        period_seconds=300,
    )
    decisions = evaluate_alerts(
        {"AHEAD": Quote(
            symbol="AHEAD",
            asset_kind=AssetKind.STOCK,
            price=200.0,
            currency="USD",
            timestamp=now,
            source="fake",
            data_kind="live",
        )},
        trigger_on_create=False,
    )
    assert len(decisions) == 1
    assert decisions[0].baseline_price == 100.0  # the past observation


def test_indicators_support_resistance_use_only_past_window():
    """support_estimate / resistance_estimate come from the last 60 bars,
    never from the future of the index."""
    idx = pd.date_range("2025-01-01", periods=30, freq="1d")
    close = [10 + i * 0.1 for i in range(30)]
    df = pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": [1] * 30}, index=idx)
    indicators = compute_indicators("A", df)
    # 30 bars -> support_estimate is the 30-bar minimum; resistance is the max.
    assert indicators.support_estimate == pytest.approx(min(close))
    assert indicators.resistance_estimate == pytest.approx(max(close))
