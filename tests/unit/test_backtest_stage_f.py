"""Tests for the Stage F validation suite."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.backtest import validation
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


def _seed_fundamentals(asset, filings):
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
# walk_forward_splits
# ---------------------------------------------------------------------------


def test_walk_forward_splits_basic():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 12, 31, tzinfo=timezone.utc)
    splits = validation.walk_forward_splits(
        start=start, end=end,
        train_days=90, test_days=30, step_days=30,
    )
    assert len(splits) >= 4
    # Each split has a non-empty train and test window.
    for s in splits:
        assert s.train_end < s.test_start
        assert s.test_end <= end


def test_walk_forward_splits_non_overlapping_tests():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 12, 31, tzinfo=timezone.utc)
    splits = validation.walk_forward_splits(
        start=start, end=end,
        train_days=90, test_days=30, step_days=30,
    )
    # Consecutive test windows must NOT overlap.
    for a, b in zip(splits, splits[1:]):
        assert a.test_end < b.test_start


def test_walk_forward_splits_rejects_short_range():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 5, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        validation.walk_forward_splits(
            start=start, end=end,
            train_days=90, test_days=30,
        )


def test_walk_forward_splits_rejects_invalid_inputs():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 12, 31, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        validation.walk_forward_splits(
            start=start, end=end,
            train_days=0, test_days=30,
        )
    with pytest.raises(ValueError):
        validation.walk_forward_splits(
            start=start, end=end,
            train_days=90, test_days=-1,
        )


def test_walk_forward_validate_runs_each_test_window(isolated_db):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(180)}
    for sym in ("NVDA", "SPY"):
        _seed("stock" if sym == "NVDA" else "etf", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("SPY", "etf")])
    splits = validation.walk_forward_splits(
        start=base, end=base + timedelta(days=179),
        train_days=60, test_days=30, step_days=30,
    )
    out = validation.walk_forward_validate(
        strategy=BuyAndHoldBenchmark(symbol="SPY", asset_kind="etf"),
        universe=universe, splits=splits,
        frequency="weekly", target_count=1,
    )
    assert out["n_splits"] == len(splits)
    assert len(out["splits"]) == len(splits)
    assert "cagr_mean" in out["aggregate"]


# ---------------------------------------------------------------------------
# leakage_audit
# ---------------------------------------------------------------------------


def test_leakage_audit_no_leak_when_no_data(isolated_db):
    """No cached data -> the audit still runs (with None/zero scores)
    and the injected future bar must not change anything."""
    universe = Universe.from_symbols([("NVDA", "stock")])
    as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    out = validation.leakage_audit(
        strategy=TopKByScore(),
        universe=universe,
        audit_dates=[as_of],
    )
    # TopKByScore returns a ScoredSymbol per universe entry; with no
    # data the score is 0; injecting a future bar must not change it.
    for f in out["findings"]:
        assert f["leak_detected"] is False
    assert out["n_leaks"] == 0


def test_leakage_audit_detects_actual_leak(isolated_db):
    """If we monkeypatch the audit to always report a leak, the
    audit's leak counter increments.  This validates the *plumbing*
    of the audit without testing for an actual leak (we proved the
    engine is leak-free elsewhere)."""
    universe = Universe.from_symbols([("NVDA", "stock")])
    as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)

    # Force a leak by monkey-patching the strategy to return a
    # different score after the future bar is inserted.
    original_rank = TopKByScore.rank

    class LeakyStrategy(TopKByScore):
        calls = 0

        def rank(self, universe, as_of):
            LeakyStrategy.calls += 1
            res = original_rank(self, universe, as_of)
            if LeakyStrategy.calls >= 2:
                # Add a constant to every score to simulate a leak.
                from monitor.research.backtest.signal import ScoredSymbol, SignalResult
                res = SignalResult(
                    as_of=as_of,
                    scored=[
                        ScoredSymbol(
                            symbol=s.symbol, asset_kind=s.asset_kind,
                            score=s.score + 1.0, as_of=s.as_of,
                            detail=s.detail,
                        ) for s in res.scored
                    ],
                )
            return res

    out = validation.leakage_audit(
        strategy=LeakyStrategy(),
        universe=universe,
        audit_dates=[as_of],
    )
    assert out["n_leaks"] >= 1


def test_leakage_audit_engine_has_no_leak(isolated_db):
    """Real audit against a real cache: the engine must NOT leak.

    Seed OHLCV + filings, run the audit, assert n_leaks == 0.
    """
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(180)}
    _seed("stock", "NVDA", bars)
    filings = [
        ("Revenues",
         base + timedelta(days=30),
         base + timedelta(days=60),
         1e9),
        ("Revenues",
         base + timedelta(days=120),
         base + timedelta(days=150),
         2e9),
    ]
    _seed_fundamentals("NVDA", filings)
    universe = Universe.from_symbols([("NVDA", "stock")])
    out = validation.leakage_audit(
        strategy=TopKByScore(),
        universe=universe,
        audit_dates=[base + timedelta(days=100), base + timedelta(days=160)],
    )
    assert out["n_leaks"] == 0, (
        f"Leak detected! findings: {[f for f in out['findings'] if f['leak_detected']]}"
    )


# ---------------------------------------------------------------------------
# determinism_audit
# ---------------------------------------------------------------------------


def test_determinism_audit_two_runs_identical(isolated_db):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    for sym in ("NVDA", "AMD"):
        _seed("stock", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("AMD", "stock")])
    out = validation.determinism_audit(
        strategy=RandomBaseline(seed_offset=0),
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=42),
        frequency="weekly",
        target_count=1,
    )
    assert out["identical"] is True
    assert out["run_a_returns_hash"] == out["run_b_returns_hash"]
    assert out["run_a_final_mv"] == out["run_b_final_mv"]


def test_determinism_audit_different_seed_different_output(isolated_db):
    """Two strategies with different seed_offsets -> different runs."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    for sym in ("NVDA", "AMD"):
        _seed("stock", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("AMD", "stock")])

    out_a = validation.determinism_audit(
        strategy=RandomBaseline(seed_offset=0),
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=42),
        frequency="weekly",
        target_count=1,
    )
    out_b = validation.determinism_audit(
        strategy=RandomBaseline(seed_offset=99),
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=42),
        frequency="weekly",
        target_count=1,
    )
    # Different seeds -> different runs.
    assert out_a["run_a_returns_hash"] != out_b["run_a_returns_hash"]


# ---------------------------------------------------------------------------
# run_all_audits
# ---------------------------------------------------------------------------


def test_run_all_audits_returns_combined_report(isolated_db):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(365)}
    for sym in ("NVDA", "SPY"):
        _seed("stock" if sym == "NVDA" else "etf", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("SPY", "etf")])
    out = validation.run_all_audits(
        strategy=BuyAndHoldBenchmark(symbol="SPY", asset_kind="etf"),
        universe=universe,
        audit_dates=[
            base + timedelta(days=150),
            base + timedelta(days=200),
            base + timedelta(days=250),
        ],
        walk_forward_train_days=60,
        walk_forward_test_days=30,
        frequency="weekly",
        target_count=1,
    )
    assert "walk_forward" in out
    assert "leakage" in out
    assert "determinism" in out
    assert "summary" in out
    assert out["summary"]["n_leaks"] == 0
    assert out["summary"]["deterministic"] is True


