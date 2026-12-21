"""Orchestrate the backtest engine and persist results.

The runner wraps :func:`event_loop.run_event_loop`, computes the
performance metrics for every strategy, and writes:

- one row per run in ``backtest_runs``
- one row per rebalance per run in ``backtest_signals``
- one row per holding per rebalance per run in ``backtest_positions``

Schema is v13 (Stage C introduces three new tables on the
operational SQLite DB; the historical DB is untouched).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from monitor.research.backtest import event_loop, metrics, signal
from monitor.research.backtest.event_loop import BacktestResult
from monitor.research.backtest.portfolio import PortfolioState
from monitor.research.backtest.strategies import (
    BuyAndHoldBenchmark,
    Strategy,
    Universe,
)
from monitor.storage import database as db
from monitor.storage.models import (
    Base,
    ResearchSnapshot,
    SchedulerJob,
    SchedulerDelivery,
)


# ---------------------------------------------------------------------------
# Schema v13: backtest tables
# ---------------------------------------------------------------------------


@dataclass
class BacktestRunRow:
    """One row per backtest run."""
    id: int
    name: str
    universe_kind: str
    universe_size: int
    start_date: str
    end_date: str
    frequency: str
    target_count: int
    initial_cash: float
    transaction_cost_bps: float
    seed: Optional[int]
    strategies_json: str
    metrics_json: str
    created_at: str


# We register the new tables on the existing ``Base``.  ``Base.metadata``
# is the SQLAlchemy declarative metadata; creating the tables uses
# the same engine the rest of the app uses.
def ensure_backtest_tables() -> None:
    """Create the backtest tables if they don't exist."""
    engine = db.engine()
    Base.metadata.create_all(engine, tables=[
        BacktestRun.__table__,
        BacktestSignal.__table__,
        BacktestPosition.__table__,
    ])


class BacktestRun(Base):
    """One row per backtest run."""
    __tablename__ = "backtest_runs"
    __table_args__ = (
        # One row per (name, frequency, target_count) so re-running
        # with the same parameters overwrites the previous result
        # rather than accumulating stale duplicates.
        # NOTE: enforced via a partial unique index in migration;
        # ORM-level uniqueness is handled by the caller.
        {"extend_existing": True},
    )
    id = Column(Integer, primary_key=True)
    name = Column(String(64), nullable=False, index=True)
    universe_kind = Column(String(32), nullable=False)
    universe_size = Column(Integer, nullable=False, default=0)
    start_date = Column(DateTime, nullable=False)
    end_date = Column(DateTime, nullable=False)
    frequency = Column(String(16), nullable=False)
    target_count = Column(Integer, nullable=False)
    initial_cash = Column(Float, nullable=False)
    transaction_cost_bps = Column(Float, nullable=False, default=10.0)
    seed = Column(Integer, nullable=True)
    strategies_json = Column(Text, nullable=False, default="[]")
    metrics_json = Column(Text, nullable=False, default="{}")
    n_periods = Column(Integer, nullable=False, default=0)
    final_mv = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))


class BacktestSignal(Base):
    """One row per (run, rebalance date, ranked symbol)."""
    __tablename__ = "backtest_signals"
    __table_args__ = (
        # Index for "show me the signals for run X".
        {"extend_existing": True},
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("backtest_runs.id", ondelete="CASCADE"), index=True)
    as_of = Column(DateTime, nullable=False, index=True)
    rank = Column(Integer, nullable=False)
    symbol = Column(String(32), nullable=False)
    asset_kind = Column(String(16), nullable=False)
    score = Column(Float, nullable=False)
    detail_json = Column(Text, nullable=False, default="{}")


class BacktestPosition(Base):
    """One row per (run, rebalance date, position)."""
    __tablename__ = "backtest_positions"
    __table_args__ = (
        {"extend_existing": True},
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("backtest_runs.id", ondelete="CASCADE"), index=True)
    as_of = Column(DateTime, nullable=False, index=True)
    symbol = Column(String(32), nullable=False)
    asset_kind = Column(String(16), nullable=False)
    shares = Column(Float, nullable=False)
    price = Column(Float, nullable=False)
    weight = Column(Float, nullable=False)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@dataclass
class RunSummary:
    run_id: int
    name: str
    strategies: List[str]
    universe_size: int
    start: datetime
    end: datetime
    frequency: str
    target_count: int
    metrics_by_strategy: Dict[str, Dict[str, float]]


def run_and_persist(
    *,
    name: str,
    strategies: Sequence[Strategy],
    universe: Universe,
    start: datetime,
    end: datetime,
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
    seed: Optional[int] = None,
) -> RunSummary:
    """Run every strategy over the same window and persist the
    combined results in one ``backtest_runs`` row.

    Returns a :class:`RunSummary` whose ``metrics_by_strategy``
    dict is keyed by strategy name.  Re-running with the same
    ``name`` overwrites the previous run (the prior run id is
    deleted first inside the same transaction).
    """
    ensure_backtest_tables()
    ppy = event_loop.periods_per_year(frequency)

    strategy_results: Dict[str, BacktestResult] = {}
    for strat in strategies:
        result = event_loop.run_event_loop(
            strategy=strat,
            universe=universe,
            start=start,
            end=end,
            frequency=frequency,
            target_count=target_count,
            initial_cash=initial_cash,
            transaction_cost_bps=transaction_cost_bps,
        )
        strategy_results[strat.name] = result

    metrics_by_strategy: Dict[str, Dict[str, float]] = {}
    for strat_name, result in strategy_results.items():
        m = metrics.compute_metrics(
            result.returns, periods_per_year=ppy,
        )
        metrics_by_strategy[strat_name] = m.as_dict()

    # Persist.
    with db.session_scope() as s:
        # Delete previous run(s) with the same name (idempotency).
        prev_ids = [
            r.id for r in s.query(BacktestRun).filter(BacktestRun.name == name).all()
        ]
        if prev_ids:
            s.query(BacktestSignal).filter(BacktestSignal.run_id.in_(prev_ids)).delete(
                synchronize_session=False,
            )
            s.query(BacktestPosition).filter(BacktestPosition.run_id.in_(prev_ids)).delete(
                synchronize_session=False,
            )
            s.query(BacktestRun).filter(BacktestRun.id.in_(prev_ids)).delete(
                synchronize_session=False,
            )
        run = BacktestRun(
            name=name,
            universe_kind=universe.entries[0][1] if universe.entries else "unknown",
            universe_size=len(universe),
            start_date=start,
            end_date=end,
            frequency=frequency,
            target_count=target_count,
            initial_cash=initial_cash,
            transaction_cost_bps=transaction_cost_bps,
            seed=seed,
            strategies_json=json.dumps([strat.name for strat in strategies]),
            metrics_json=json.dumps(metrics_by_strategy, default=str),
            n_periods=max(
                (r.n_periods() for r in strategy_results.values()), default=0
            ),
            final_mv=max(
                (r.final_mv for r in strategy_results.values()), default=0.0
            ),
        )
        s.add(run)
        s.flush()
        run_id = run.id
        # Persist signals + positions for every strategy using the
        # cached ranking captured by the event loop (no need to
        # re-run the strategy per date).
        for strat_name, result in strategy_results.items():
            for rec in result.period_records:
                ranked = rec.ranking
                if ranked is None:
                    continue
                for rank_idx, sc in enumerate(ranked.scored):
                    s.add(BacktestSignal(
                        run_id=run_id,
                        as_of=rec.as_of,
                        rank=rank_idx + 1,
                        symbol=sc.symbol,
                        asset_kind=sc.asset_kind,
                        score=sc.score,
                        detail_json=json.dumps(sc.detail, default=str),
                    ))
                # Positions: every held symbol at this rebalance.
                target_set = set(rec.targets)
                weight_map = rec.weights
                for sym in target_set:
                    s.add(BacktestPosition(
                        run_id=run_id,
                        as_of=rec.as_of,
                        symbol=sym,
                        asset_kind=(
                            "stock"
                            if any(s_ == sym and k_ == "stock" for s_, k_ in universe)
                            else "etf" if any(s_ == sym and k_ == "etf" for s_, k_ in universe)
                            else "crypto"
                        ),
                        shares=0.0,  # placeholder; we don't persist exact shares
                        price=0.0,   # placeholder; price at this as_of is in the signal layer
                        weight=weight_map.get(sym, 0.0),
                    ))
    return RunSummary(
        run_id=run_id,
        name=name,
        strategies=[strat.name for strat in strategies],
        universe_size=len(universe),
        start=start,
        end=end,
        frequency=frequency,
        target_count=target_count,
        metrics_by_strategy=metrics_by_strategy,
    )


def latest_run_summary(name: str) -> Optional[RunSummary]:
    """Re-load the most recent run for ``name``."""
    ensure_backtest_tables()
    with db.session_scope() as s:
        run = (
            s.query(BacktestRun)
            .filter(BacktestRun.name == name)
            .order_by(BacktestRun.created_at.desc())
            .first()
        )
        if run is None:
            return None
        return RunSummary(
            run_id=run.id,
            name=run.name,
            strategies=json.loads(run.strategies_json),
            universe_size=run.universe_size,
            start=run.start_date,
            end=run.end_date,
            frequency=run.frequency,
            target_count=run.target_count,
            metrics_by_strategy=json.loads(run.metrics_json),
        )


# ---------------------------------------------------------------------------
# Stage D: side-by-side comparison runner
# ---------------------------------------------------------------------------


@dataclass
class ComparisonRun:
    """Result of a side-by-side multi-strategy comparison."""
    run_name: str
    universe_size: int
    start: datetime
    end: datetime
    frequency: str
    target_count: int
    transaction_cost_bps: float
    rows: List[Dict[str, Any]]   # one row per strategy+config
    ranking: List[str]           # strategy names ordered by CAGR desc


def run_comparison(
    *,
    name: str,
    strategies: Sequence[Strategy],
    universe: "Universe",
    start: datetime,
    end: datetime,
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
    also_run_no_fee: bool = True,
    no_fee_strategies: Optional[Sequence[str]] = None,
    seed: Optional[int] = None,
) -> ComparisonRun:
    """Run every strategy (and optionally their 0-bps variant) and
    emit a side-by-side comparison.

    The output ``rows`` list is one dict per (strategy, config)
    pair, carrying every metric + the strategy name + a flag
    indicating whether the run was at 0 bps.  ``ranking`` is the
    list of strategy names ordered by CAGR descending; ties broken
    by Sharpe descending.

    Persists each (strategy, config) as a separate ``backtest_runs``
    row keyed by ``name`` (the no-fee variants use a suffix like
    ``_NoFee``).  Idempotent: re-running overwrites prior rows.
    """
    ensure_backtest_tables()
    ppy = event_loop.periods_per_year(frequency)
    rows: List[Dict[str, Any]] = []

    def _exec(strat: Strategy, fee_bps: float, suffix: str) -> Dict[str, Any]:
        result = event_loop.run_event_loop(
            strategy=strat,
            universe=universe,
            start=start,
            end=end,
            frequency=frequency,
            target_count=target_count,
            initial_cash=initial_cash,
            transaction_cost_bps=fee_bps,
        )
        m = metrics.compute_metrics(result.returns, periods_per_year=ppy)
        # Per-strategy run name so multiple strategies don't
        # overwrite each other's persisted row.
        run_name = f"{name}__{strat.name}{suffix}"
        run_and_persist(
            name=run_name,
            strategies=[strat],
            universe=universe,
            start=start,
            end=end,
            frequency=frequency,
            target_count=target_count,
            initial_cash=initial_cash,
            transaction_cost_bps=fee_bps,
            seed=seed,
        )
        return {
            "strategy": strat.name,
            "fee_bps": fee_bps,
            "no_fee": fee_bps == 0.0,
            "n_periods": result.n_periods(),
            "final_mv": result.final_mv,
            **m.as_dict(),
        }

    # Main runs (with fees).
    for strat in strategies:
        rows.append(_exec(strat, transaction_cost_bps, ""))

    # No-fee variants (so the comparison isolates the strategy
    # effect from cost drag).  Only for strategies whose behaviour
    # depends on transaction costs - BuyAndHold pays only one round
    # trip so its no-fee variant is identical to its with-fee run;
    # we still run it for completeness so the user sees the row.
    if also_run_no_fee:
        no_fee_targets = (
            set(no_fee_strategies)
            if no_fee_strategies is not None
            else {s.name for s in strategies}
        )
        for strat in strategies:
            if strat.name not in no_fee_targets:
                continue
            rows.append(_exec(strat, 0.0, "_NoFee"))

    # Rank by CAGR desc, Sharpe desc, MaxDD asc.
    def _sort_key(r):
        return (-r["cagr"], -r["sharpe"], r["max_drawdown"])
    ranked = sorted(rows, key=_sort_key)
    return ComparisonRun(
        run_name=name,
        universe_size=len(universe),
        start=start,
        end=end,
        frequency=frequency,
        target_count=target_count,
        transaction_cost_bps=transaction_cost_bps,
        rows=rows,
        ranking=[r["strategy"] for r in ranked],
    )


# ---------------------------------------------------------------------------
# Stage E: multi-window comparison + significance
# ---------------------------------------------------------------------------


@dataclass
class WindowSpec:
    """One window in a multi-window comparison."""
    label: str
    start: datetime
    end: datetime


@dataclass
class MultiWindowRun:
    """Result of a multi-window significance comparison."""
    run_name: str
    windows: List[WindowSpec]
    per_window_returns: Dict[str, Dict[str, List[float]]]
    per_window_metrics: Dict[str, Dict[str, Dict[str, float]]]
    aggregate: Dict[str, Dict[str, float]]
    paired_bootstrap: Dict[str, Dict[str, "stats.BootstrapCI"]]
    paired_t_test: Dict[str, Dict[str, "stats.PairedTTest"]]
    deflated_sharpe: Dict[str, float]


def run_comparison_windows(
    *,
    name: str,
    strategies: Sequence[Strategy],
    universe: Universe,
    windows: Sequence[WindowSpec],
    baseline: Optional[Strategy] = None,
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
    seed: Optional[int] = None,
    n_bootstrap: int = 1000,
    bootstrap_seed: int = 42,
) -> MultiWindowRun:
    """Run every strategy across every window and compute significance
    statistics against the baseline (default = BuyAndHold SPY).

    The deflated Sharpe is computed across all (strategy, window)
    pairs so the multiple-testing correction reflects the total
    search space.
    """
    from monitor.research.backtest import stats

    if baseline is None:
        baseline = BuyAndHoldBenchmark(symbol="SPY", asset_kind="etf")
    seen_names = {s.name for s in strategies}
    if baseline.name not in seen_names:
        all_strats = list(strategies) + [baseline]
    else:
        all_strats = list(strategies)

    per_window_returns: Dict[str, Dict[str, List[float]]] = {}
    for strat in all_strats:
        per_window_returns[strat.name] = {}
        for window in windows:
            result = event_loop.run_event_loop(
                strategy=strat,
                universe=universe,
                start=window.start,
                end=window.end,
                frequency=frequency,
                target_count=target_count,
                initial_cash=initial_cash,
                transaction_cost_bps=transaction_cost_bps,
            )
            per_window_returns[strat.name][window.label] = result.returns

    per_window_metrics: Dict[str, Dict[str, Dict[str, float]]] = {}
    for strat in all_strats:
        per_window_metrics[strat.name] = {}
        for window in windows:
            from monitor.research.backtest import metrics
            m = metrics.compute_metrics(
                per_window_returns[strat.name][window.label],
                periods_per_year=event_loop.periods_per_year(frequency),
            )
            per_window_metrics[strat.name][window.label] = m.as_dict()

    aggregate = stats.multi_window_summary(
        per_window_returns,
        periods_per_year=event_loop.periods_per_year(frequency),
        labels={w.label: w.start.isoformat() for w in windows},
    )

    paired_bootstrap: Dict[str, Dict[str, stats.BootstrapCI]] = {baseline.name: {}}
    paired_t_test: Dict[str, Dict[str, stats.PairedTTest]] = {baseline.name: {}}
    baseline_returns_by_window = per_window_returns[baseline.name]
    for strat in strategies:
        sa_concat: List[float] = []
        sb_concat: List[float] = []
        for window in windows:
            sa = per_window_returns[strat.name][window.label]
            sb = baseline_returns_by_window[window.label]
            n = min(len(sa), len(sb))
            sa_concat.extend(sa[:n])
            sb_concat.extend(sb[:n])
        if len(sa_concat) < 5:
            continue
        paired_bootstrap[baseline.name][strat.name] = stats.paired_bootstrap_diff(
            sa_concat, sb_concat,
            metric="sharpe", n_bootstrap=n_bootstrap, seed=bootstrap_seed,
            periods_per_year=event_loop.periods_per_year(frequency),
        )
        paired_t_test[baseline.name][strat.name] = stats.paired_t_test(
            sa_concat, sb_concat,
        )

    all_sharpes = []
    for strat in all_strats:
        for window in windows:
            all_sharpes.append(per_window_metrics[strat.name][window.label]["sharpe"])
    deflated = stats.deflated_sharpe(
        all_sharpes,
        n_trials=len(all_sharpes),
        periods_per_year=event_loop.periods_per_year(frequency),
    )

    return MultiWindowRun(
        run_name=name,
        windows=list(windows),
        per_window_returns=per_window_returns,
        per_window_metrics=per_window_metrics,
        aggregate=aggregate,
        paired_bootstrap=paired_bootstrap,
        paired_t_test=paired_t_test,
        deflated_sharpe=deflated,
    )
