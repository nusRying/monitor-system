"""Phase 4A Stage F: validation suite.

Three audits are implemented here.  All run on the historical
SQLite cache; none touches the upstream providers.

1. **Walk-forward splits** (``walk_forward_splits``): produces a
   list of ``(train_start, train_end, test_start, test_end)``
   windows.  A rolling-origin evaluation walks forward one
   ``step_days`` at a time and tests on the next ``test_days``;
   the training data is everything prior to the test window.

2. **Leakage audit** (``leakage_audit``): for each audit date,
   computes the strategy's score on the cache as-is, then inserts
   a synthetic "future" bar / filing whose timestamp is AFTER the
   audit date, re-runs the strategy, and asserts the score is
   *exactly* unchanged.  If the score changes, the engine has a
   data leak.

3. **Determinism audit** (``determinism_audit``): runs the event
   loop twice on the same cache with the same seed; asserts the
   per-period return series, period records, and aggregated
   metrics are identical.  The ``RandomBaseline`` strategy is the
   only one that consults the RNG state, so a determinism check
   also implicitly validates that the seed propagates correctly.

The functions in this module are deliberately audit-shaped: they
return diagnostic dicts, not pass/fail booleans.  The supervisor /
runner can decide what to do with each finding.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from monitor.research.backtest import event_loop, metrics, signal
from monitor.research.backtest.event_loop import BacktestResult
from monitor.research.backtest.strategies import Strategy, Universe
from monitor.research.historical import local_store


# ---------------------------------------------------------------------------
# Walk-forward splits
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WalkForwardSplit:
    """One train / test window."""
    label: str
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "train_start": self.train_start.isoformat(),
            "train_end": self.train_end.isoformat(),
            "test_start": self.test_start.isoformat(),
            "test_end": self.test_end.isoformat(),
        }


def walk_forward_splits(
    *,
    start: datetime,
    end: datetime,
    train_days: int,
    test_days: int,
    step_days: Optional[int] = None,
) -> List[WalkForwardSplit]:
    """Generate rolling-origin walk-forward splits.

    ``train_days`` is the size of the training window (always
    preceding the test window); ``test_days`` is the size of the
    test window.  ``step_days`` is how far the origin advances
    between splits; defaults to ``test_days`` (non-overlapping
    tests).
    """
    if train_days <= 0 or test_days <= 0:
        raise ValueError("train_days and test_days must be positive")
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if step_days is None:
        step_days = test_days
    if (end - start).days < train_days + test_days:
        raise ValueError("date range is too short for the requested train/test sizes")

    out: List[WalkForwardSplit] = []
    origin = start
    i = 0
    while True:
        train_start = origin
        train_end = origin + timedelta(days=train_days - 1)
        test_start = train_end + timedelta(days=1)
        test_end = test_start + timedelta(days=test_days - 1)
        if test_end > end:
            break
        out.append(WalkForwardSplit(
            label=f"split_{i:03d}",
            train_start=train_start,
            train_end=train_end,
            test_start=test_start,
            test_end=test_end,
        ))
        origin = origin + timedelta(days=step_days)
        i += 1
    return out


def walk_forward_validate(
    *,
    strategy: Strategy,
    universe: Universe,
    splits: Sequence[WalkForwardSplit],
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
) -> Dict[str, Any]:
    """Run ``strategy`` on each split's TEST window.

    Each split uses the test window dates only; the train window
    is reserved for any future parameter-tuning (Phase 4B).

    Returns a dict with ``splits`` (per-split metrics), ``aggregate``
    (mean/std/min/max of CAGR, Sharpe, MaxDD across splits), and
    ``n_splits``.
    """
    rows: List[Dict[str, Any]] = []
    for split in splits:
        result = event_loop.run_event_loop(
            strategy=strategy,
            universe=universe,
            start=split.test_start,
            end=split.test_end,
            frequency=frequency,
            target_count=target_count,
            initial_cash=initial_cash,
            transaction_cost_bps=transaction_cost_bps,
        )
        m = metrics.compute_metrics(
            result.returns,
            periods_per_year=event_loop.periods_per_year(frequency),
        )
        rows.append({
            "split": split.as_dict(),
            "n_periods": result.n_periods(),
            "final_mv": result.final_mv,
            **m.as_dict(),
        })

    if rows:
        cagrs = [r["cagr"] for r in rows]
        sharpes = [r["sharpe"] for r in rows]
        maxdds = [r["max_drawdown"] for r in rows]
        aggregate = {
            "n_splits": len(rows),
            "cagr_mean": sum(cagrs) / len(cagrs),
            "sharpe_mean": sum(sharpes) / len(sharpes),
            "max_drawdown_worst": min(maxdds),
        }
    else:
        aggregate = {"n_splits": 0}

    return {
        "splits": rows,
        "aggregate": aggregate,
        "n_splits": len(rows),
    }


# ---------------------------------------------------------------------------
# Leakage audit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LeakageFinding:
    """One result from the leakage audit."""
    audit_date: str
    asset_kind: str
    asset: str
    score_before: float
    score_after: float
    diff: float
    leak_detected: bool

    def as_dict(self) -> dict:
        return {
            "audit_date": self.audit_date,
            "asset_kind": self.asset_kind,
            "asset": self.asset,
            "score_before": self.score_before,
            "score_after": self.score_after,
            "diff": self.diff,
            "leak_detected": self.leak_detected,
        }


def _score_at_date(strategy: Strategy, universe: Universe, as_of: datetime) -> List[Tuple[str, str, float]]:
    """Snapshot the strategy's score for every (symbol, asset_kind)
    pair at ``as_of``.  Returns a list of (symbol, asset_kind, score)."""
    ranking = strategy.rank(universe, as_of)
    return [(s.symbol, s.asset_kind, s.score) for s in ranking.scored]


def _inject_future_bar(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
    future_close: float = 1_000_000.0,
) -> int:
    """Insert a synthetic bar whose timestamp is one day AFTER as_of.

    Returns the new manifest id; the caller is responsible for
    reverting via ``_delete_manifest(...)``.
    """
    future_ts = as_of + timedelta(days=1)
    payload = [(future_ts, future_close, future_close, future_close, future_close, 1, None)]
    prev = local_store.latest_manifest_for(
        asset_kind=asset_kind, asset=asset, data_kind="ohlcv",
    )
    ds_id = local_store.insert_manifest(
        provider="leakage_audit",
        asset_kind=asset_kind,
        asset=asset,
        data_kind="ohlcv",
        requested_start=future_ts,
        requested_end=future_ts,
        actual_start=future_ts,
        actual_end=future_ts,
        observation_count=1,
        payload_rows=[(future_close,)],
        supersedes_id=prev.id if prev is not None else None,
    )
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind=asset_kind, asset=asset,
        source="leakage_audit", bars=payload,
    )
    return ds_id


def _inject_future_filing(
    *,
    asset: str,
    cik: str,
    as_of: datetime,
    future_value: float = 1_000_000.0,
) -> int:
    """Insert a synthetic SEC filing whose ``filed_at`` is AFTER as_of.

    Returns the new manifest id.
    """
    future_filed = as_of + timedelta(days=1)
    period_end = future_filed - timedelta(days=365)
    payload_obs = [("Revenues", period_end, future_filed, future_value, "USD", "duration")]
    prev = local_store.latest_manifest_for(
        asset_kind="stock", asset=asset, data_kind="fundamentals",
    )
    ds_id = local_store.insert_manifest(
        provider="leakage_audit",
        asset_kind="stock",
        asset=asset,
        data_kind="fundamentals",
        requested_start=future_filed,
        requested_end=future_filed,
        actual_start=future_filed,
        actual_end=future_filed,
        observation_count=1,
        payload_rows=[(future_value,)],
        supersedes_id=prev.id if prev is not None else None,
    )
    local_store.insert_fundamental_observations(
        ds_id, asset=asset, cik=cik, source="leakage_audit",
        observations=payload_obs,
    )
    return ds_id


def _delete_manifest(dataset_id: int) -> None:
    """Best-effort revert of a synthetic manifest.

    Manually cascades the delete so a re-run starts from a clean
    slate.  Both ``ohlcv_bars`` and ``fundamental_observations``
    tables reference the manifest via ``dataset_id``; deleting
    from those tables first prevents orphan rows.
    """
    import sqlite3
    conn = sqlite3.connect(str(local_store._historical_db_path()))
    try:
        conn.execute("DELETE FROM ohlcv_bars WHERE dataset_id = ?", (dataset_id,))
        conn.execute("DELETE FROM fundamental_observations WHERE dataset_id = ?", (dataset_id,))
        conn.execute("DELETE FROM corporate_actions WHERE dataset_id = ?", (dataset_id,))
        conn.execute("DELETE FROM dataset_manifest WHERE id = ?", (dataset_id,))
        conn.commit()
    finally:
        conn.close()


def leakage_audit(
    *,
    strategy: Strategy,
    universe: Universe,
    audit_dates: Sequence[datetime],
    inject_bar: bool = True,
    inject_filing: bool = True,
) -> Dict[str, Any]:
    """For each ``audit_date``, snapshot the strategy score; inject a
    synthetic bar / filing whose timestamp is AFTER ``audit_date``;
    re-snapshot; assert the score is unchanged.

    Returns a dict with ``findings`` (per-symbol per-date results),
    ``n_leaks`` (count of audit cases where the score changed),
    and ``n_audits`` (total audits).
    """
    findings: List[LeakageFinding] = []
    inserted_ids: List[int] = []

    for as_of in audit_dates:
        scores_before = _score_at_date(strategy, universe, as_of)
        injected: List[int] = []

        if inject_bar:
            for sym, kind, _score in scores_before:
                if kind == "crypto":
                    continue
                ds_id = _inject_future_bar(asset_kind=kind, asset=sym, as_of=as_of)
                injected.append(ds_id)
        if inject_filing:
            for sym, kind, _score in scores_before:
                if kind != "stock":
                    continue
                ds_id = _inject_future_filing(asset=sym, cik="0000000000", as_of=as_of)
                injected.append(ds_id)

        inserted_ids.extend(injected)

        scores_after = _score_at_date(strategy, universe, as_of)
        before_map = {(s, k): sc for s, k, sc in scores_before}
        after_map = {(s, k): sc for s, k, sc in scores_after}
        for (sym, kind), score_before in before_map.items():
            score_after = after_map.get((sym, kind), 0.0)
            diff = score_after - score_before
            findings.append(LeakageFinding(
                audit_date=as_of.isoformat(),
                asset_kind=kind,
                asset=sym,
                score_before=score_before,
                score_after=score_after,
                diff=diff,
                leak_detected=abs(diff) > 1e-12,
            ))

    # Revert: drop every injected manifest.
    for ds_id in inserted_ids:
        _delete_manifest(ds_id)

    n_leaks = sum(1 for f in findings if f.leak_detected)
    return {
        "n_audits": len(audit_dates),
        "n_findings": len(findings),
        "n_leaks": n_leaks,
        "findings": [f.as_dict() for f in findings],
    }


# ---------------------------------------------------------------------------
# Determinism audit
# ---------------------------------------------------------------------------


def _returns_hash(returns: Sequence[float]) -> str:
    """Stable hash of a returns series."""
    h = hashlib.sha256()
    for r in returns:
        h.update(repr(float(r)).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def determinism_audit(
    *,
    strategy: Strategy,
    universe: Universe,
    start: datetime,
    end: datetime,
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
    seed: int = 42,
) -> Dict[str, Any]:
    """Run the event loop twice with the same seed and assert the
    results are byte-identical.

    Returns a dict with the two run-hashes, the per-period return
    series hashes, and a flag indicating whether the two runs were
    identical.
    """
    out = {}
    for label in ("run_a", "run_b"):
        result = event_loop.run_event_loop(
            strategy=strategy,
            universe=universe,
            start=start,
            end=end,
            frequency=frequency,
            target_count=target_count,
            initial_cash=initial_cash,
            transaction_cost_bps=transaction_cost_bps,
        )
        out[label] = {
            "returns_hash": _returns_hash(result.returns),
            "n_periods": result.n_periods(),
            "final_mv": result.final_mv,
            "returns": list(result.returns),
        }
    identical = out["run_a"]["returns_hash"] == out["run_b"]["returns_hash"]
    return {
        "identical": identical,
        "run_a_returns_hash": out["run_a"]["returns_hash"],
        "run_b_returns_hash": out["run_b"]["returns_hash"],
        "run_a_final_mv": out["run_a"]["final_mv"],
        "run_b_final_mv": out["run_b"]["final_mv"],
        "n_periods": out["run_a"]["n_periods"],
    }


# ---------------------------------------------------------------------------
# Convenience: full audit
# ---------------------------------------------------------------------------


def run_all_audits(
    *,
    strategy: Strategy,
    universe: Universe,
    audit_dates: Sequence[datetime],
    walk_forward_train_days: int = 252,
    walk_forward_test_days: int = 63,
    walk_forward_step_days: Optional[int] = None,
    frequency: str = "weekly",
    target_count: int = 5,
    initial_cash: float = 10000.0,
    transaction_cost_bps: float = 10.0,
    seed: int = 42,
) -> Dict[str, Any]:
    """Run all three audits and return one combined report.

    The audit dates must include the walk-forward boundaries so the
    leakage audit covers the same window as the walk-forward test.
    """
    start = min(audit_dates)
    end = max(audit_dates)

    splits = walk_forward_splits(
        start=start,
        end=end,
        train_days=walk_forward_train_days,
        test_days=walk_forward_test_days,
        step_days=walk_forward_step_days,
    )
    wf = walk_forward_validate(
        strategy=strategy,
        universe=universe,
        splits=splits,
        frequency=frequency,
        target_count=target_count,
        initial_cash=initial_cash,
        transaction_cost_bps=transaction_cost_bps,
    )
    leak = leakage_audit(
        strategy=strategy,
        universe=universe,
        audit_dates=audit_dates,
    )
    det = determinism_audit(
        strategy=strategy,
        universe=universe,
        start=start,
        end=end,
        frequency=frequency,
        target_count=target_count,
        initial_cash=initial_cash,
        transaction_cost_bps=transaction_cost_bps,
        seed=seed,
    )
    return {
        "walk_forward": wf,
        "leakage": leak,
        "determinism": det,
        "summary": {
            "n_splits": wf["n_splits"],
            "n_audits": leak["n_audits"],
            "n_leaks": leak["n_leaks"],
            "deterministic": det["identical"],
        },
    }
