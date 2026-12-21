"""Tests for the equal-weight top-K portfolio.

Tests use hand-built price series with KNOWN MV paths so a refactor
cannot silently break the math.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from monitor.research.backtest import portfolio


def _date(y, m, d):
    return datetime(y, m, d, tzinfo=timezone.utc)


def _state(cash=10000.0, positions=None):
    return portfolio.PortfolioState(cash=cash, positions=positions or {})


def test_market_value_no_positions():
    s = _state(cash=1000.0)
    assert s.market_value({}) == 1000.0


def test_market_value_with_positions():
    s = _state(cash=500.0)
    s.positions["AAPL"] = portfolio.Position("AAPL", 10, 100.0, _date(2024, 1, 1))
    # 500 + 10 * 102 = 1520
    assert s.market_value({"AAPL": 102.0}) == pytest.approx(1520.0)


def test_rebalance_buy_when_empty():
    """First rebalance on an empty portfolio: cash -> equal-weight
    positions, no sells."""
    s = _state(cash=10000.0)
    res = portfolio.rebalance(
        state=s,
        target_symbols=["A", "B"],
        prices={"A": 100.0, "B": 200.0},
        as_of=_date(2024, 1, 1),
        target_count=2,
        transaction_cost_bps=0.0,
    )
    assert res.held_value_before == 10000.0
    # Equal weight = 5000 / A and 5000 / B
    assert s.positions["A"].shares == pytest.approx(50.0)
    assert s.positions["B"].shares == pytest.approx(25.0)
    # Cash should be ~0 after 2 buys with 0 fee
    assert s.cash == pytest.approx(0.0, abs=1e-6)
    assert len(res.trades) == 2


def test_rebalance_trim_when_target_shrinks():
    """Drop one symbol, sell it, hold the other at new MV."""
    s = portfolio.PortfolioState(
        cash=0.0,
        positions={
            "A": portfolio.Position("A", 50, 100.0, _date(2024, 1, 1)),
            "B": portfolio.Position("B", 25, 200.0, _date(2024, 1, 1)),
        },
    )
    res = portfolio.rebalance(
        state=s,
        target_symbols=["A"],
        prices={"A": 110.0, "B": 210.0},
        as_of=_date(2024, 1, 8),
        target_count=1,
        transaction_cost_bps=0.0,
    )
    # MV before = 50*110 + 25*210 = 5500 + 5250 = 10750
    assert res.held_value_before == pytest.approx(10750.0)
    # Sold B for 25*210 = 5250; A rebalance absorbs it.
    # target A = 10750/110 = 97.727 shares -> bought 47.727 @ 110 = 5250
    assert "B" not in s.positions
    assert s.positions["A"].shares == pytest.approx(10750.0 / 110.0)
    # No leftover cash; the sale of B funded the additional A buy.
    assert s.cash == pytest.approx(0.0, abs=1e-6)


def test_rebalance_transaction_cost_shrinks_position_size():
    """With 10 bps round-trip fees, the position size shrinks AND
    the MV drops by the fees (cash is fully invested; fees come
    out of share count)."""
    s = _state(cash=10000.0)
    portfolio.rebalance(
        state=s,
        target_symbols=["A", "B"],
        prices={"A": 100.0, "B": 200.0},
        as_of=_date(2024, 1, 1),
        target_count=2,
        transaction_cost_bps=10.0,
    )
    assert s.positions["A"].shares < 50.0
    assert s.positions["B"].shares < 25.0
    assert s.cash == pytest.approx(0.0, abs=1e-6)
    mv = s.market_value({"A": 100.0, "B": 200.0})
    assert mv == pytest.approx(10000.0 - 10.0, abs=0.1)


def test_rebalance_zero_target_count_no_op():
    s = portfolio.PortfolioState(
        cash=1000.0,
        positions={"A": portfolio.Position("A", 10, 100.0, _date(2024, 1, 1))},
    )
    res = portfolio.rebalance(
        state=s,
        target_symbols=["A", "B"],
        prices={"A": 100.0, "B": 100.0},
        as_of=_date(2024, 1, 8),
        target_count=0,
    )
    assert res.trades == []
    assert s.cash == 1000.0
    assert "A" in s.positions


def test_rebalance_no_eligible_targets():
    s = _state(cash=10000.0)
    res = portfolio.rebalance(
        state=s,
        target_symbols=["A"],
        prices={},
        as_of=_date(2024, 1, 1),
        target_count=2,
    )
    assert res.target_symbols == []
    assert s.cash == 10000.0


def test_rebalance_turnover_tracks():
    """turnover = sum(|notional|) / pre-MV."""
    s = portfolio.PortfolioState(
        cash=0.0,
        positions={
            "A": portfolio.Position("A", 50, 100.0, _date(2024, 1, 1)),
            "B": portfolio.Position("B", 25, 200.0, _date(2024, 1, 1)),
        },
    )
    # MV = 50*100 + 25*200 = 10000
    res = portfolio.rebalance(
        state=s,
        target_symbols=["A", "C"],
        prices={"A": 100.0, "B": 200.0, "C": 50.0},
        as_of=_date(2024, 1, 8),
        target_count=2,
        transaction_cost_bps=0.0,
    )
    # Sold B for 5000; bought C for 5000; total traded = 10000
    # MV unchanged at 10000 (no price moves).
    assert res.turnover == pytest.approx(1.0)


def test_period_return_hand_built():
    s1 = portfolio.PortfolioState(
        cash=0.0,
        positions={"A": portfolio.Position("A", 100, 10.0, _date(2024, 1, 1))},
    )
    s2 = portfolio.PortfolioState(
        cash=0.0,
        positions={"A": portfolio.Position("A", 100, 10.0, _date(2024, 1, 1))},
    )
    r = portfolio.period_return(
        s1, s2,
        prices_before={"A": 10.0},
        prices_after={"A": 11.0},
    )
    # 100*11 / 100*10 - 1 = 0.10
    assert r == pytest.approx(0.10)


def test_period_return_with_cash_drag():
    s = portfolio.PortfolioState(cash=500.0, positions={})
    r = portfolio.period_return(
        s, s,
        prices_before={},
        prices_after={},
    )
    assert r == 0.0
