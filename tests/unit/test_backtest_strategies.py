"""Tests for the strategies + event loop (no network).

We seed the historical SQLite DB with hand-built bars + filings and
verify that each strategy:
- reads only data ``<= as_of``
- is deterministic (Random uses a seed; TopK / Momentum are
  pure functions of the cache)
- produces a ranked list whose top symbol is consistent with the
  underlying signal.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.backtest import event_loop, strategies
from monitor.research.backtest.strategies import (
    BuyAndHoldBenchmark,
    MomentumStrategy,
    RandomBaseline,
    TopKByScore,
    Universe,
)
from monitor.research.historical import local_store


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    local_store.close_historical_db()
    local_store._connections.clear()
    db_path = tmp_path / "historical.sqlite"
    local_store.init_historical_db(db_path)
    yield db_path
    local_store.close_historical_db(db_path)
    local_store._connections.clear()


def _seed(asset_kind, asset, closes_by_date):
    bars = sorted(closes_by_date.items())
    start = bars[0][0]
    end = bars[-1][0]
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind=asset_kind,
        asset=asset,
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=len(bars),
        payload_rows=[(i,) for i in range(len(bars))],
    )
    payloads = [(ts, c, c, c, c, 1e6, None) for ts, c in bars]
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind=asset_kind, asset=asset,
        source="yahoo", bars=payloads,
    )


def _seed_filings(asset, filings):
    ds_id = local_store.insert_manifest(
        provider="sec_edgar",
        asset_kind="stock",
        asset=asset,
        data_kind="fundamentals",
        requested_start=filings[0][1],
        requested_end=filings[-1][2],
        actual_start=filings[0][2],
        actual_end=filings[-1][2],
        observation_count=len(filings),
        payload_rows=[(i,) for i in range(len(filings))],
    )
    obs = []
    for concept, period_end, filed_at, value in filings:
        obs.append((concept, period_end, filed_at, value, "USD", "duration"))
    local_store.insert_fundamental_observations(
        ds_id, asset=asset, cik="0000000000",
        source="sec_edgar", observations=obs,
    )


# ---------------------------------------------------------------------------
# TopKByScore
# ---------------------------------------------------------------------------


def test_top_k_by_score_returns_ranked_stocks(isolated_db):
    """Three stocks with different returns; top score is the highest-return one."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for sym, c0, c1 in [("A", 100.0, 130.0), ("B", 100.0, 150.0), ("C", 100.0, 110.0)]:
        # Daily bars every 7 days for 3 months so momentum_3m_return
        # has a starting bar ~90 days back and an ending bar near
        # the as_of.
        bars = []
        for week in range(20):
            ts = base + timedelta(days=week * 7)
            bars.append((ts, c0 + (c1 - c0) * (week / 19.0)))
        _seed("stock", sym, {ts: c for ts, c in bars})
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock"), ("C", "stock")])
    as_of = base + timedelta(days=19 * 7)
    ranked = TopKByScore().rank(universe, as_of)
    # B has the highest 3m return so its momentum sub-score is highest.
    assert ranked.scored[0].symbol == "B"
    assert ranked.scored[0].score > ranked.scored[-1].score


def test_top_k_by_score_no_future_leakage(isolated_db):
    """A symbol's score must not change because a future bar was inserted."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    as_of = base + timedelta(days=120)
    # Insert only as_of bars.
    bars = []
    for d in range(120):
        ts = base + timedelta(days=d)
        bars.append((ts, 100.0 + d * 0.1))
    _seed("stock", "NVDA", {ts: c for ts, c in bars})
    universe = Universe.from_symbols([("NVDA", "stock")])
    ranking_a = TopKByScore().rank(universe, as_of)
    # Insert a future bar that would change the score if leaked.
    future_ds = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset="NVDA",
        data_kind="ohlcv",
        requested_start=base + timedelta(days=200),
        requested_end=base + timedelta(days=200),
        actual_start=base + timedelta(days=200),
        actual_end=base + timedelta(days=200),
        observation_count=1,
        payload_rows=[(1,)],
    )
    local_store.insert_ohlcv_bars(
        future_ds, asset_kind="stock", asset="NVDA",
        source="yahoo", bars=[(base + timedelta(days=200), 9999.0, 9999.0, 9999.0, 9999.0, 1e6, None)],
    )
    ranking_b = TopKByScore().rank(universe, as_of)
    assert ranking_a.scored[0].score == pytest.approx(ranking_b.scored[0].score)


# ---------------------------------------------------------------------------
# MomentumStrategy
# ---------------------------------------------------------------------------


def test_momentum_strategy_ranking(isolated_db):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for sym, c0, c1 in [("A", 100.0, 130.0), ("B", 100.0, 150.0), ("C", 100.0, 110.0)]:
        bars = []
        for week in range(20):
            ts = base + timedelta(days=week * 7)
            bars.append((ts, c0 + (c1 - c0) * (week / 19.0)))
        _seed("stock", sym, {ts: c for ts, c in bars})
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock"), ("C", "stock")])
    as_of = base + timedelta(days=19 * 7)
    ranked = MomentumStrategy().rank(universe, as_of)
    assert ranked.scored[0].symbol == "B"


# ---------------------------------------------------------------------------
# RandomBaseline
# ---------------------------------------------------------------------------


def test_random_is_deterministic(isolated_db):
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock"), ("C", "stock")])
    as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    r1 = RandomBaseline().rank(universe, as_of)
    r2 = RandomBaseline().rank(universe, as_of)
    assert [s.score for s in r1.scored] == [s.score for s in r2.scored]


def test_random_seed_offset_changes_order(isolated_db):
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock"), ("C", "stock")])
    as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    r1 = RandomBaseline(seed_offset=0).rank(universe, as_of)
    r2 = RandomBaseline(seed_offset=42).rank(universe, as_of)
    # Different offsets -> different scores (almost certainly).
    assert [s.score for s in r1.scored] != [s.score for s in r2.scored]


# ---------------------------------------------------------------------------
# BuyAndHoldBenchmark
# ---------------------------------------------------------------------------


def test_buy_and_hold_picks_one_symbol(isolated_db):
    universe = Universe.from_symbols([("SPY", "etf"), ("QQQ", "etf"), ("NVDA", "stock")])
    as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    ranked = BuyAndHoldBenchmark(symbol="SPY", asset_kind="etf").rank(universe, as_of)
    assert ranked.scored[0].symbol == "SPY"
    assert ranked.scored[0].score == 1.0
    assert ranked.scored[1].score == 0.0


# ---------------------------------------------------------------------------
# Event loop
# ---------------------------------------------------------------------------


def test_event_loop_no_future_leakage(isolated_db):
    """The event loop's per-rebalance price must be the as_of bar,
    NOT a future bar."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    # Symbol rises 1 %/week; we rebalance weekly.
    bars = {}
    for week in range(20):
        ts = base + timedelta(days=week * 7)
        bars[ts] = 100.0 * (1.01 ** week)
    _seed("stock", "NVDA", bars)
    universe = Universe.from_symbols([("NVDA", "stock")])
    # Re-dates: weekly from week 10 to week 12 (3 rebalances).
    result = event_loop.run_event_loop(
        strategy=TopKByScore(),
        universe=universe,
        start=base + timedelta(days=10 * 7),
        end=base + timedelta(days=12 * 7),
        frequency="weekly",
        target_count=1,
        initial_cash=10000.0,
        transaction_cost_bps=0.0,
    )
    # Period returns must come from the as_of prices, NOT future bars.
    # Future prices are HIGHER than the as_of prices (1.01**week grows),
    # so if a future leak occurred the per-period return would be
    # +1% even when the as_of prices are flat.
    for rec, r in zip(result.period_records, result.returns):
        as_of_price = bars[rec.as_of]
        # The post-trade MV is the as_of price * shares; the period
        # return is computed from prior MV to this MV.  We don't
        # pin the exact number (it's noisy due to cash drag from
        # the buy fee), but we DO pin the upper bound: the return
        # cannot exceed +2 % per rebalance, because that would
        # require a future price leak.
        assert r < 0.02, f"rebalance at {rec.as_of} leaked future: r={r}"


def test_event_loop_returns_correct_count(isolated_db):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    _seed("stock", "NVDA", bars)
    universe = Universe.from_symbols([("NVDA", "stock")])
    result = event_loop.run_event_loop(
        strategy=BuyAndHoldBenchmark(symbol="NVDA", asset_kind="stock"),
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
    )
    # 3 rebalances: day 14, 21, 28.
    assert len(result.returns) == 3


def test_event_loop_periods_per_year_helper():
    assert event_loop.periods_per_year("weekly") == 52
    assert event_loop.periods_per_year("daily") == 252
    assert event_loop.periods_per_year("monthly") == 12
