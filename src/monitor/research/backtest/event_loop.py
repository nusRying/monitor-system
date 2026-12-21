"""Walk-forward event loop for the backtester.

The loop iterates over rebalance dates (default weekly).  At each
date ``as_of``:

1. ``strategy.rank(universe, as_of)`` produces a ranked list.
2. ``portfolio.rebalance(state, target_symbols, prices, as_of, ...)``
   reshapes the holdings to the top-K targets at the as_of price.
3. The next iteration uses the *post-trade* state; mark-to-market
   at the next rebalance's as_of date gives the period return.

The loop NEVER reads a price / observation whose timestamp is later
than ``as_of``.  The signal layer restricts itself to
``local_store.get_*_as_of``; the portfolio only receives a price
dict that is computed from those as_of-restricted rows.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence

from monitor.research.backtest import portfolio, signal
from monitor.research.backtest.portfolio import PortfolioState, RebalanceResult
from monitor.research.backtest.signal import SignalResult
from monitor.research.backtest.strategies import Strategy, Universe
from monitor.research.historical import local_store


@dataclass
class PeriodRecord:
    """State captured at each rebalance date."""
    as_of: datetime
    targets: List[str]
    weights: Dict[str, float]
    ranking: Optional[SignalResult] = None
    period_return: Optional[float] = None
    mv_before: float = 0.0
    mv_after: float = 0.0
    turnover: float = 0.0


@dataclass
class BacktestResult:
    """Result of a single strategy run."""
    strategy_name: str
    universe_size: int
    rebalance_dates: List[datetime] = field(default_factory=list)
    period_records: List[PeriodRecord] = field(default_factory=list)
    initial_cash: float = 0.0
    final_mv: float = 0.0
    returns: List[float] = field(default_factory=list)

    def n_periods(self) -> int:
        return len(self.returns)


def _rebalance_dates(
    *,
    start: datetime,
    end: datetime,
    frequency: str,
) -> List[datetime]:
    """Generate rebalance dates between ``start`` and ``end``.

    ``frequency`` is one of ``weekly`` (every 7 days), ``daily``
    (every day), ``monthly`` (every 30 days), or ``quarterly``
    (every 90 days).  All dates are UTC midnight.
    """
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    step_days = {
        "daily": 1,
        "weekly": 7,
        "monthly": 30,
        "quarterly": 90,
    }.get(frequency)
    if step_days is None:
        raise ValueError(f"unsupported frequency: {frequency!r}")
    out = []
    cur = start
    while cur <= end:
        out.append(cur)
        cur = cur + timedelta(days=step_days)
    return out


def _price_at_or_before(asset_kind: str, asset: str, as_of: datetime) -> Optional[float]:
    """Latest close with timestamp <= as_of.  Returns None if no bar exists."""
    bars = local_store.get_ohlcv_as_of(
        asset_kind=asset_kind, asset=asset, as_of=as_of,
    )
    if not bars:
        return None
    return bars[-1][4]  # last bar's close


def _prices_for(symbols: Sequence[Tuple[str, str]], as_of: datetime) -> Dict[str, float]:
    """Build a {symbol: close} dict, dropping symbols without a price."""
    out: Dict[str, float] = {}
    for s, k in symbols:
        p = _price_at_or_before(k, s, as_of)
        if p is not None and p > 0:
            out[s] = p
    return out


def run_event_loop(
    *,
    strategy: Strategy,
    universe: Universe,
    start: datetime,
    end: datetime,
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
) -> BacktestResult:
    """Walk forward over rebalance dates.

    Returns a :class:`BacktestResult` whose ``returns`` list holds
    the per-rebalance period return in chronological order.
    """
    state = PortfolioState(cash=initial_cash)
    dates = _rebalance_dates(start=start, end=end, frequency=frequency)
    records: List[PeriodRecord] = []
    returns: List[float] = []

    for i, as_of in enumerate(dates):
        # 1. Rank the universe at as_of.
        ranking: SignalResult = strategy.rank(universe, as_of)
        targets = [s.symbol for s in ranking.scored]

        # 2. Mark-to-market pre-trade (using prior post-trade state).
        prices_pre = _prices_for(universe.entries, as_of)
        mv_before = state.market_value(prices_pre)

        # 3. Reshape portfolio to top-K targets.
        res = portfolio.rebalance(
            state=state,
            target_symbols=targets,
            prices=prices_pre,
            as_of=as_of,
            target_count=target_count,
            transaction_cost_bps=transaction_cost_bps,
        )

        # 4. Compute period return (vs. last rebalance's close).
        #    For the first rebalance, the period return is the move
        #    from initial cash (1.0 equity) to post-trade MV.
        if i == 0:
            r = (res.held_value_after / initial_cash) - 1.0
        else:
            last_mv = records[-1].mv_after
            if last_mv > 0:
                r = (res.held_value_after / last_mv) - 1.0
            else:
                r = 0.0
        returns.append(r)

        records.append(PeriodRecord(
            as_of=as_of,
            targets=res.target_symbols,
            weights=res.target_weights,
            ranking=ranking,
            period_return=r,
            mv_before=res.held_value_before,
            mv_after=res.held_value_after,
            turnover=res.turnover,
        ))

    final_mv = state.market_value(_prices_for(universe.entries, end))
    return BacktestResult(
        strategy_name=strategy.name,
        universe_size=len(universe),
        rebalance_dates=dates,
        period_records=records,
        initial_cash=initial_cash,
        final_mv=final_mv,
        returns=returns,
    )


def periods_per_year(frequency: str) -> int:
    return {
        "daily": 252,
        "weekly": 52,
        "monthly": 12,
        "quarterly": 4,
    }.get(frequency, 52)
