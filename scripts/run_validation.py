"""Run the Stage F validation suite against the historical cache.

Emits three audits:

- **Walk-forward cross-validation** — split the date range into
  rolling-origin train/test windows.
- **Leakage audit** — at each audit date, snapshot the strategy's
  scores, inject a synthetic bar / filing whose timestamp is
  AFTER the audit date, re-snapshot, assert the scores are
  unchanged.  Cleans up the injected rows after each audit.
- **Determinism audit** — run the event loop twice on the same
  cache with the same seed; assert byte-identical returns.

Example::

    conda run -n amazon-research python -u scripts/run_validation.py \
        --start 2024-06-01 --end 2026-12-01 \
        --strategies "TopKByScore,BuyAndHold" \
        --report docs/PHASE_4F_VALIDATION_REPORT.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# Default universe (same as Stage D).
DEFAULT_UNIVERSE = [
    ("AAPL", "stock"), ("MSFT", "stock"), ("GOOGL", "stock"),
    ("AMZN", "stock"), ("META", "stock"), ("NVDA", "stock"),
    ("AMD", "stock"), ("AVGO", "stock"), ("TSM", "stock"),
    ("JPM", "stock"), ("XOM", "stock"), ("JNJ", "stock"),
    ("UNH", "stock"), ("LLY", "stock"),
    ("SPY", "etf"), ("QQQ", "etf"), ("VOO", "etf"),
    ("VTI", "etf"), ("DIA", "etf"), ("IWM", "etf"),
    ("XLK", "etf"), ("AGG", "etf"),
    ("COIN:bitcoin", "crypto"), ("COIN:ethereum", "crypto"),
    ("COIN:solana", "crypto"), ("COIN:binancecoin", "crypto"),
    ("COIN:cardano", "crypto"),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage F validation suite")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--n-audit-dates", type=int, default=4)
    parser.add_argument("--walk-forward-train-days", type=int, default=252)
    parser.add_argument("--walk-forward-test-days", type=int, default=63)
    parser.add_argument("--walk-forward-step-days", type=int, default=None)
    parser.add_argument("--frequency", default="weekly",
                        choices=["daily", "weekly", "monthly", "quarterly"])
    parser.add_argument("--target-count", type=int, default=3)
    parser.add_argument("--strategies", default="TopKByScore,BuyAndHold")
    parser.add_argument("--initial-cash", type=float, default=10000.0)
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--run-name", default="phase4a_f_canon")
    parser.add_argument("--report", type=Path,
                        default=Path("docs/PHASE_4F_VALIDATION_REPORT.json"))
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.data_dir is None:
        tmp = tempfile.mkdtemp(prefix="validation-")
        os.environ["MONITOR_DATA_DIR"] = tmp
        import shutil
        shutil.copy(ROOT / "data" / "historical.sqlite",
                    Path(tmp) / "historical.sqlite")
    else:
        args.data_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MONITOR_DATA_DIR"] = str(args.data_dir)

    from monitor.core.config import get_settings
    get_settings.cache_clear()
    from monitor.research.backtest import validation
    from monitor.research.backtest.strategies import (
        BuyAndHoldBenchmark,
        MomentumStrategy,
        RandomBaseline,
        TopKByScore,
        EqualWeightUniverse,
        RiskParity,
        Universe,
        strategy_by_name,
    )

    universe = Universe.from_symbols(DEFAULT_UNIVERSE)
    requested = [s.strip() for s in args.strategies.split(",") if s.strip()]
    strategies = []
    for name in requested:
        if name == "BuyAndHold":
            strategies.append(BuyAndHoldBenchmark(symbol="SPY", asset_kind="etf"))
        elif name == "TopKByScore":
            strategies.append(TopKByScore())
        elif name == "Momentum":
            strategies.append(MomentumStrategy())
        elif name == "Random":
            strategies.append(RandomBaseline())
        elif name == "EqualWeightUniverse":
            strategies.append(EqualWeightUniverse())
        elif name == "RiskParity":
            strategies.append(RiskParity())
        else:
            strategies.append(strategy_by_name(name))

    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc)
    total_days = (end - start).days
    if args.n_audit_dates < 1:
        raise ValueError("n-audit-dates must be >= 1")
    step = max(1, total_days // (args.n_audit_dates + 1))
    audit_dates = [
        start + timedelta(days=i * step) for i in range(1, args.n_audit_dates + 1)
    ]

    print(f"==> Running validation suite {args.run_name} "
          f"({len(strategies)} strategies, {len(audit_dates)} audit dates)", flush=True)
    out: Dict[str, Any] = {
        "run_name": args.run_name,
        "audit_dates": [d.isoformat() for d in audit_dates],
        "strategies": [s.name for s in strategies],
        "per_strategy": {},
        "summary": {
            "all_deterministic": True,
            "all_leak_free": True,
            "n_strategies": len(strategies),
        },
    }
    for strat in strategies:
        print(f"  auditing {strat.name}...", flush=True)
        audit_out = validation.run_all_audits(
            strategy=strat,
            universe=universe,
            audit_dates=audit_dates,
            walk_forward_train_days=args.walk_forward_train_days,
            walk_forward_test_days=args.walk_forward_test_days,
            walk_forward_step_days=args.walk_forward_step_days,
            frequency=args.frequency,
            target_count=args.target_count,
            initial_cash=args.initial_cash,
            transaction_cost_bps=args.transaction_cost_bps,
            seed=args.seed,
        )
        out["per_strategy"][strat.name] = audit_out
        if audit_out["summary"]["n_leaks"] > 0:
            out["summary"]["all_leak_free"] = False
        if not audit_out["summary"]["deterministic"]:
            out["summary"]["all_deterministic"] = False

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(out, indent=2, default=str))
    print(f"==> Wrote {args.report}")
    print()
    print(
        f"All deterministic: {out['summary']['all_deterministic']}\n"
        f"All leak-free:      {out['summary']['all_leak_free']}"
    )
    for strat_name, audit_out in out["per_strategy"].items():
        s = audit_out["summary"]
        print(
            f"  {strat_name:18s}  splits={s['n_splits']:2d}  "
            f"audits={s['n_audits']:2d}  leaks={s['n_leaks']:2d}  "
            f"deterministic={s['deterministic']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
