"""Run a side-by-side multi-strategy comparison backtest.

The Stage D canonical run uses the Phase 4A config universe:
- stock: AAPL, MSFT, GOOGL, AMZN, META, NVDA, AMD, AVGO, TSM, JPM,
         XOM, JNJ, UNH, LLY
- etf:   SPY, QQQ, VOO, VTI, DIA, IWM, XLK, AGG
- crypto: COIN:bitcoin, COIN:ethereum, COIN:solana, COIN:binancecoin,
          COIN:cardano

The strategies run are:

- TopKByScore (the production replay; primary)
- Momentum3M (3m return)
- RandomBaseline (seeded; Stage E's hit-rate baseline)
- BuyAndHold SPY (the canonical buy-and-hold comparison)
- EqualWeightUniverse (passive; Stage D's new baseline)
- RiskParity (inverse-vol; Stage D's new baseline)

Each strategy runs once with 10 bps round-trip fees AND once at
0 bps so the comparison isolates the strategy effect from the
cost drag.

Example::

    conda run -n amazon-research python -u scripts/run_comparison.py \
        --start 2024-06-01 --end 2026-12-01 \
        --frequency weekly --target-count 5 \
        --run-name phase4a_d_canon \
        --report docs/PHASE_4D_COMPARISON_REPORT.json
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


# Default universe from config/research.example.yaml.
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
    parser = argparse.ArgumentParser(description="Multi-strategy comparison")
    parser.add_argument("--start", required=True, help="ISO date (UTC midnight)")
    parser.add_argument("--end", required=True, help="ISO date (UTC midnight)")
    parser.add_argument("--frequency", default="weekly",
                        choices=["daily", "weekly", "monthly", "quarterly"])
    parser.add_argument("--target-count", type=int, default=5)
    parser.add_argument("--strategies", default="TopKByScore,Momentum,Random,BuyAndHold,EqualWeightUniverse,RiskParity")
    parser.add_argument("--initial-cash", type=float, default=10000.0)
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--no-fee-strategies", default=None,
                        help="comma-separated subset; default = all strategies")
    parser.add_argument("--run-name", default="phase4a_d_canon")
    parser.add_argument("--report", type=Path,
                        default=Path("docs/PHASE_4D_COMPARISON_REPORT.json"))
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="override MONITOR_DATA_DIR (default: ephemeral tempdir)")
    args = parser.parse_args(argv)

    if args.data_dir is None:
        tmp = tempfile.mkdtemp(prefix="comparison-")
        os.environ["MONITOR_DATA_DIR"] = tmp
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

    no_fee_set = None
    if args.no_fee_strategies:
        no_fee_set = set(s.strip() for s in args.no_fee_strategies.split(","))

    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc)

    print(f"==> Running comparison {args.run_name} "
          f"({len(strategies)} strategies x with + no-fee, "
          f"universe={len(universe)}) "
          f"from {args.start} to {args.end}", flush=True)
    summary = runner.run_comparison(
        name=args.run_name,
        strategies=strategies,
        universe=universe,
        start=start,
        end=end,
        frequency=args.frequency,
        target_count=args.target_count,
        initial_cash=args.initial_cash,
        transaction_cost_bps=args.transaction_cost_bps,
        also_run_no_fee=True,
        no_fee_strategies=no_fee_set,
    )

    out = {
        "run_name": summary.run_name,
        "universe_size": summary.universe_size,
        "start": summary.start.isoformat(),
        "end": summary.end.isoformat(),
        "frequency": summary.frequency,
        "target_count": summary.target_count,
        "transaction_cost_bps": summary.transaction_cost_bps,
        "ranking_by_cagr": summary.ranking,
        "rows": summary.rows,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(out, indent=2, default=str))
    print(f"==> Wrote {args.report}")
    print()
    print(f"  {'Strategy':18s}  {'CAGR':>8s}  {'Sharpe':>7s}  {'MaxDD':>8s}  "
          f"{'Hit':>6s}  {'Vol':>6s}  {'n':>4s}  {'fee':>5s}")
    for r in summary.rows:
        print(
            f"  {r['strategy'] + ('*NF' if r['no_fee'] else '   '):18s}  "
            f"{r['cagr']*100:7.2f}%  "
            f"{r['sharpe']:6.2f}  "
            f"{r['max_drawdown']*100:7.2f}%  "
            f"{r['hit_rate']*100:5.1f}%  "
            f"{r['volatility']*100:5.1f}%  "
            f"{r['n_periods']:4d}  "
            f"{r['fee_bps']:5.1f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
