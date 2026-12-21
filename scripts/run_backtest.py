"""Run a backtest end-to-end against the populated historical DB.

Uses the existing ``amazon-research`` env.  No new dependencies.

Example::

    conda run -n amazon-research python -u scripts/run_backtest.py \
        --symbols NVDA,AMD,MSFT,GOOGL,AVGO \
        --start 2024-01-01 --end 2026-12-01 \
        --frequency weekly --target-count 5 \
        --strategies TopKByScore,Momentum,Random,BuyAndHold \
        --run-name phase4a_canon \
        --report docs/PHASE_4C_BACKTEST_REPORT.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a backtest")
    parser.add_argument("--symbols", required=True,
                        help="comma-separated (symbol,asset_kind) pairs; "
                             "asset_kind defaults to stock unless symbol is COIN:* (crypto) "
                             "or in {SPY,QQQ,VOO,VTI,DIA,IWM,XLK,AGG} (etf)")
    parser.add_argument("--start", required=True,
                        help="ISO date (UTC midnight)")
    parser.add_argument("--end", required=True,
                        help="ISO date (UTC midnight)")
    parser.add_argument("--frequency", default="weekly",
                        choices=["daily", "weekly", "monthly", "quarterly"])
    parser.add_argument("--target-count", type=int, default=5)
    parser.add_argument("--strategies", default="TopKByScore,Momentum,Random,BuyAndHold",
                        help="comma-separated strategy names")
    parser.add_argument("--initial-cash", type=float, default=10000.0)
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--run-name", default="phase4a_canon")
    parser.add_argument("--report", type=Path,
                        default=Path("docs/PHASE_4C_BACKTEST_REPORT.json"))
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="override MONITOR_DATA_DIR (default: ephemeral tempdir)")
    args = parser.parse_args(argv)

    if args.data_dir is None:
        tmp = tempfile.mkdtemp(prefix="backtest-")
        os.environ["MONITOR_DATA_DIR"] = tmp
        # Copy the historical DB into our tempdir so it lives next
        # to the operational DB.
        import shutil
        shutil.copy(ROOT / "data" / "historical.sqlite",
                    Path(tmp) / "historical.sqlite")
    else:
        args.data_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MONITOR_DATA_DIR"] = str(args.data_dir)

    from monitor.core.config import get_settings
    get_settings.cache_clear()
    from monitor.research.backtest import runner
    from monitor.research.backtest.strategies import (
        BuyAndHoldBenchmark,
        MomentumStrategy,
        RandomBaseline,
        TopKByScore,
        Universe,
    )

    pairs = []
    for entry in args.symbols.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            sym, kind = entry.split(":", 1)
        elif entry.startswith("COIN:"):
            sym, kind = entry, "crypto"
        elif entry in {"SPY", "QQQ", "VOO", "VTI", "DIA", "IWM", "XLK", "AGG"}:
            sym, kind = entry, "etf"
        else:
            sym, kind = entry, "stock"
        pairs.append((sym, kind))
    universe = Universe.from_symbols(pairs)

    strat_map = {
        "TopKByScore": TopKByScore(),
        "Momentum": MomentumStrategy(),
        "Random": RandomBaseline(),
        "BuyAndHold": BuyAndHoldBenchmark(symbol=pairs[0][0], asset_kind=pairs[0][1]),
    }
    strategies = [strat_map[n] for n in args.strategies.split(",") if n in strat_map]

    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc)

    print(f"==> Running backtest {args.run_name} with {len(strategies)} strategies "
          f"over {len(universe)} symbols from {args.start} to {args.end}", flush=True)
    summary = runner.run_and_persist(
        name=args.run_name,
        strategies=strategies,
        universe=universe,
        start=start,
        end=end,
        frequency=args.frequency,
        target_count=args.target_count,
        initial_cash=args.initial_cash,
        transaction_cost_bps=args.transaction_cost_bps,
    )

    out = {
        "run_id": summary.run_id,
        "run_name": summary.name,
        "strategies": summary.strategies,
        "universe_size": summary.universe_size,
        "start": summary.start.isoformat(),
        "end": summary.end.isoformat(),
        "frequency": summary.frequency,
        "target_count": summary.target_count,
        "metrics_by_strategy": summary.metrics_by_strategy,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(out, indent=2, default=str))
    print(f"==> Wrote {args.report}")
    for strat_name, m in summary.metrics_by_strategy.items():
        print(
            f"  {strat_name:14s}  CAGR={m['cagr']*100:7.2f}%  "
            f"Sharpe={m['sharpe']:5.2f}  "
            f"maxDD={m['max_drawdown']*100:7.2f}%  "
            f"hit={m['hit_rate']*100:5.1f}%  "
            f"n={m['n_periods']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
