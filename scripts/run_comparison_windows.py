"""Run the Stage E multi-window comparison + significance.

Splits the date range into N equal-length windows and runs every
strategy on every window, then emits:

- per-window metrics
- aggregate (mean / std / min / max) per strategy
- paired-bootstrap CI on Sharpe vs the baseline
- paired t-test on per-period returns vs the baseline
- deflated Sharpe across all (strategy, window) pairs

Example::

    conda run -n amazon-research python -u scripts/run_comparison_windows.py \
        --start 2024-06-01 --end 2026-12-01 --n-windows 4 \
        --frequency weekly --target-count 3 \
        --strategies "TopKByScore,Momentum,Random,BuyAndHold,EqualWeightUniverse,RiskParity" \
        --run-name phase4a_e_canon \
        --report docs/PHASE_4E_MULTIWINDOW_REPORT.json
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


# Same default universe as scripts/run_comparison.py.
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
    parser = argparse.ArgumentParser(description="Multi-window significance comparison")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--n-windows", type=int, default=4)
    parser.add_argument("--frequency", default="weekly",
                        choices=["daily", "weekly", "monthly", "quarterly"])
    parser.add_argument("--target-count", type=int, default=3)
    parser.add_argument("--strategies",
                        default="TopKByScore,Momentum,Random,BuyAndHold,EqualWeightUniverse,RiskParity")
    parser.add_argument("--initial-cash", type=float, default=10000.0)
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--n-bootstrap", type=int, default=500)
    parser.add_argument("--run-name", default="phase4a_e_canon")
    parser.add_argument("--report", type=Path,
                        default=Path("docs/PHASE_4E_MULTIWINDOW_REPORT.json"))
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.data_dir is None:
        tmp = tempfile.mkdtemp(prefix="multiwindow-")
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
    from monitor.research.backtest.runner import WindowSpec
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
    if args.n_windows <= 0 or total_days < args.n_windows:
        raise ValueError("invalid --n-windows or window too short")

    # Split the date range into N equal-length windows.
    window_days = total_days // args.n_windows
    windows = []
    for i in range(args.n_windows):
        w_start = start + timedelta(days=i * window_days)
        w_end = start + timedelta(days=(i + 1) * window_days)
        if i == args.n_windows - 1:
            w_end = end
        windows.append(WindowSpec(
            label=f"w{i+1}",
            start=w_start,
            end=w_end,
        ))

    print(f"==> Running multi-window comparison {args.run_name}: "
          f"{len(strategies)} strategies x {len(windows)} windows "
          f"({args.start} -> {args.end})", flush=True)
    summary = runner.run_comparison_windows(
        name=args.run_name,
        strategies=strategies,
        universe=universe,
        windows=windows,
        frequency=args.frequency,
        target_count=args.target_count,
        initial_cash=args.initial_cash,
        transaction_cost_bps=args.transaction_cost_bps,
        n_bootstrap=args.n_bootstrap,
    )

    # Build a JSON-serialisable report.
    out = {
        "run_name": summary.run_name,
        "n_windows": len(summary.windows),
        "windows": [
            {"label": w.label, "start": w.start.isoformat(), "end": w.end.isoformat()}
            for w in summary.windows
        ],
        "per_window_metrics": summary.per_window_metrics,
        "aggregate": summary.aggregate,
        "paired_bootstrap_vs_buyandhold": {
            baseline_name: {
                strat_name: ci.as_dict()
                for strat_name, ci in strat_cis.items()
            }
            for baseline_name, strat_cis in summary.paired_bootstrap.items()
        },
        "paired_t_test_vs_buyandhold": {
            baseline_name: {
                strat_name: t.as_dict()
                for strat_name, t in strat_t.items()
            }
            for baseline_name, strat_t in summary.paired_t_test.items()
        },
        "deflated_sharpe": summary.deflated_sharpe,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(out, indent=2, default=str))
    print(f"==> Wrote {args.report}")
    print()
    print(f"  {'Strategy':18s}  {'CAGR avg':>9s}  {'CAGR std':>9s}  "
          f"{'Sharpe avg':>10s}  {'Sharpe std':>10s}  "
          f"{'MaxDD worst':>11s}  {'n':>4s}")
    for strat_name in sorted(summary.aggregate):
        a = summary.aggregate[strat_name]
        print(
            f"  {strat_name:18s}  {a['cagr_mean']*100:8.2f}%  {a['cagr_std']*100:7.2f}%  "
            f"{a['sharpe_mean']:10.3f}  {a['sharpe_std']:10.3f}  "
            f"{a['max_drawdown_worst']*100:10.2f}%  {a['n_windows']:4d}"
        )
    print()
    print(f"Deflated Sharpe (n_trials={summary.deflated_sharpe['n_trials']}):")
    print(
        f"  observed    = {summary.deflated_sharpe['observed_sharpe']:.3f}\n"
        f"  expected_max under null = {summary.deflated_sharpe['expected_max_sharpe_under_null']:.3f}\n"
        f"  deflated    = {summary.deflated_sharpe['deflated_sharpe']:.3f}\n"
        f"  P(signal)   = {summary.deflated_sharpe['prob_sharpe_is_signal']:.3f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
