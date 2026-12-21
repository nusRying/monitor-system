"""Tests for the Stage D comparison strategies + comparison runner."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.backtest import event_loop, runner
from monitor.research.backtest.signal import ScoredSymbol, SignalResult
from monitor.research.backtest.strategies import (
    BUILTIN_STRATEGIES,
    BuyAndHoldBenchmark,
    EqualWeightUniverse,
    MomentumStrategy,
    RandomBaseline,
    RiskParity,
    TopKByScore,
    Universe,
    strategy_by_name,
)
from monitor.research.historical import local_store
from monitor.storage import database as db


@pytest.fixture()
def isolated_dbs(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()
    local_store.close_historical_db()
    local_store._connections.clear()
    hist_path = tmp_path / "historical.sqlite"
    local_store.init_historical_db(hist_path)
    yield tmp_path
    db.reset_engine()
    local_store.close_historical_db()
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


# ---------------------------------------------------------------------------
# EqualWeightUniverse
# ---------------------------------------------------------------------------


def test_equal_weight_universe_picks_all(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    for sym in ("A", "B", "C"):
        _seed("stock", sym, bars)
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock"), ("C", "stock")])
    as_of = base + timedelta(days=30)
    ranked = EqualWeightUniverse().rank(universe, as_of)
    assert [s.symbol for s in ranked.scored] == ["A", "B", "C"]
    assert all(s.score == 1.0 for s in ranked.scored)


def test_equal_weight_universe_empty_universe(isolated_dbs):
    universe = Universe.from_symbols([])
    ranked = EqualWeightUniverse().rank(universe, datetime.now(timezone.utc))
    assert ranked.scored == []


# ---------------------------------------------------------------------------
# RiskParity
# ---------------------------------------------------------------------------


def test_risk_parity_ranks_low_vol_first(isolated_dbs):
    """A with low vol ranks higher than B with high vol."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    # A: monotonically rising (low vol).
    a_bars = {base + timedelta(days=d): 100.0 + 0.01 * d for d in range(60)}
    # B: very volatile.
    b_bars = {}
    for d in range(60):
        ts = base + timedelta(days=d)
        # alternate +5 and -5 around 100
        b_bars[ts] = 100.0 + (5.0 if d % 2 == 0 else -5.0)
    _seed("stock", "A", a_bars)
    _seed("stock", "B", b_bars)
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock")])
    as_of = base + timedelta(days=30)
    ranked = RiskParity().rank(universe, as_of)
    # A's inv_vol > B's inv_vol, so A ranks first.
    assert ranked.scored[0].symbol == "A"
    assert ranked.scored[1].symbol == "B"
    assert ranked.scored[0].score > ranked.scored[1].score


def test_risk_parity_missing_history_scores_zero(isolated_dbs):
    """A symbol with no bars in the 30d window gets score 0."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    a_bars = {base + timedelta(days=d): 100.0 for d in range(60)}
    _seed("stock", "A", a_bars)
    # B: not seeded at all -> no bars.
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock")])
    as_of = base + timedelta(days=30)
    ranked = RiskParity().rank(universe, as_of)
    # A has a positive score; B is 0.
    b_score = next(s.score for s in ranked.scored if s.symbol == "B")
    assert b_score == 0.0


# ---------------------------------------------------------------------------
# Built-in registry
# ---------------------------------------------------------------------------


def test_builtin_registry_covers_six_strategies():
    assert set(BUILTIN_STRATEGIES) == {
        "TopKByScore", "Momentum", "Random",
        "BuyAndHold", "EqualWeightUniverse", "RiskParity",
    }


def test_strategy_by_name_resolves_all_six():
    """Each registry key resolves to a strategy.  The registry key
    may alias a class whose ``name`` attribute is the canonical
    display name (e.g. ``Momentum`` -> ``Momentum3M``)."""
    canonical = {
        "TopKByScore": "TopKByScore",
        "Momentum": "Momentum3M",
        "Random": "Random",
        "BuyAndHold": "BuyAndHold",
        "EqualWeightUniverse": "EqualWeightUniverse",
        "RiskParity": "RiskParity",
    }
    for registry_key, expected in canonical.items():
        if registry_key == "BuyAndHold":
            s = strategy_by_name(registry_key, buy_and_hold_symbol=("SPY", "etf"))
            assert isinstance(s, BuyAndHoldBenchmark)
        else:
            s = strategy_by_name(registry_key)
        assert s.name == expected, f"{registry_key} -> {s.name} (expected {expected})"


def test_strategy_by_name_unknown_raises():
    with pytest.raises(KeyError):
        strategy_by_name("NoSuchStrategy")


# ---------------------------------------------------------------------------
# Comparison runner
# ---------------------------------------------------------------------------


def test_run_comparison_produces_rows_for_each_strategy(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for sym in ("A", "B", "C", "D"):
        bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
        _seed("stock", sym, bars)
    universe = Universe.from_symbols(
        [("A", "stock"), ("B", "stock"), ("C", "stock"), ("D", "stock")]
    )
    summary = runner.run_comparison(
        name="stage_d_comparison",
        strategies=[
            TopKByScore(),
            EqualWeightUniverse(),
            RiskParity(),
            MomentumStrategy(),
        ],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=42),
        frequency="weekly",
        target_count=2,
        transaction_cost_bps=10.0,
        also_run_no_fee=True,
    )
    # 4 strategies x 2 (with + without fees) = 8 rows.
    assert len(summary.rows) == 8
    # The ranking sorts by CAGR desc, Sharpe desc, MaxDD asc.
    assert len(summary.ranking) == 8
    # Every row has the expected keys.
    expected_keys = {
        "strategy", "fee_bps", "no_fee", "n_periods", "final_mv",
        "total_return", "cagr", "sharpe", "max_drawdown",
        "volatility", "hit_rate", "best_period", "worst_period",
    }
    for r in summary.rows:
        assert expected_keys <= r.keys()


def test_run_comparison_persists_each_run(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    for sym in ("A", "B"):
        _seed("stock", sym, bars)
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock")])
    runner.run_comparison(
        name="persist_check",
        strategies=[TopKByScore(), RiskParity()],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
        transaction_cost_bps=10.0,
        also_run_no_fee=True,
    )
    # Each (strategy, config) writes a separate backtest_runs row.
    with db.session_scope() as s:
        names = [
            r.name for r in s.query(runner.BacktestRun)
            .filter(runner.BacktestRun.name.like("persist_check%")).all()
        ]
    assert "persist_check__TopKByScore" in names
    assert "persist_check__TopKByScore_NoFee" in names
    assert "persist_check__RiskParity" in names
    assert "persist_check__RiskParity_NoFee" in names
    with_fee = [n for n in names if not n.endswith("_NoFee")]
    no_fee = [n for n in names if n.endswith("_NoFee")]
    assert len(with_fee) == 2
    assert len(no_fee) == 2


def test_run_comparison_idempotent_overwrite(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    for sym in ("A", "B"):
        _seed("stock", sym, bars)
    universe = Universe.from_symbols([("A", "stock"), ("B", "stock")])
    runner.run_comparison(
        name="idem_d",
        strategies=[TopKByScore()],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
        also_run_no_fee=False,
    )
    runner.run_comparison(
        name="idem_d",
        strategies=[TopKByScore()],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
        also_run_no_fee=False,
    )
    # Each (strategy) write lands in a separate row keyed by
    # {name}__{strategy}.  Re-running overwrites the prior one.
    with db.session_scope() as s:
        n = s.query(runner.BacktestRun).filter(
            runner.BacktestRun.name == "idem_d__TopKByScore"
        ).count()
        assert n == 1
