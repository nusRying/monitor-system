# Phase 4A — Stage D Hand-off (Comparison Strategies)

> **Status: Awaiting supervisor approval before Stage E.**
> Branch: `dev/phase-4a-backtesting` at the Stage D tip (see commit hash below).
> Comparison report: `docs/PHASE_4D_COMPARISON_REPORT.json`.
> Live comparison transcript: `docs/PHASE_4D_COMPARISON_TRANSCRIPT.txt`.
> Coverage expansion: `docs/PHASE_4D_BACKFILL_REPORT.json` (now 27 symbols; 11.29 MiB).

---

## 1. What Stage D delivers

Two new comparison strategies + a side-by-side comparison runner
that runs every strategy on the same window and emits a single
report.

### New strategies

| Strategy | What it does |
|---|---|
| `EqualWeightUniverse` | Buys and holds every eligible symbol in the universe at equal weight; the *passive* baseline.  Pays the cost of rebalancing every period (so the cost drag is visible in the with-fee column). |
| `RiskParity` | Ranks by inverse 30-day realised volatility and equal-weights the top-K; the *risk-controlled* baseline.  Symbols without a 30-day window get score 0. |

### New signal primitive

`signal.volatility_over_window(asset_kind, asset, as_of, window_days=30)`
returns the sample standard deviation of per-bar log-returns over
``[as_of - window_days, as_of]``.  None when fewer than 2 bars are
visible.  This is the input the `RiskParity` strategy ranks by.

### New runner

`runner.run_comparison(...)` runs every strategy (and optionally a
0-bps no-fee variant of each) and returns a `ComparisonRun` with:

- `rows` — one dict per (strategy, fee config) carrying every metric.
- `ranking` — strategy names ordered by CAGR desc, Sharpe desc, MaxDD asc.

Each (strategy, fee) combination persists a separate `backtest_runs`
row keyed by `{run_name}__{strategy}{suffix}` so two strategies never
overwrite each other's persisted rows.  Idempotent: re-running
overwrites prior rows for the same key.

### New CLI

`scripts/run_comparison.py` drives the Stage D canonical run on the
27-symbol universe.

## 2. Stage D canonical run

```
universe = 27 symbols (stock × 14, ETF × 8, crypto × 5)
start    = 2024-06-01
end      = 2026-12-01
frequency = weekly (131 rebalances)
target_count = 3 (top-3 by strategy)
initial_cash = $10,000
transaction_cost_bps = 10 (with-fee column) / 0 (no-fee column)
```

The comparison runner produced 12 rows (6 strategies × with-fee + no-fee).

### With-fee results (10 bps round-trip)

| Rank | Strategy              | CAGR    | Sharpe | MaxDD    | Hit  | Vol   |
|-----:|-----------------------|--------:|-------:|---------:|-----:|------:|
|    1 | EqualWeightUniverse   |  28.20% |  1.17  | -25.22%  | 55.7%| 23.6% |
|    2 | TopKByScore           |  14.96% |  0.73  | -22.80%  | 56.5%| 22.7% |
|    3 | Random                |  14.50% |  0.62  | -34.56%  | 55.7%| 28.8% |
|    4 | BuyAndHold (SPY)      |  14.20% |  1.09  | -13.18%  | 56.5%| 12.9% |
|    5 | Momentum3M            |  12.97% |  0.59  | -32.02%  | 53.4%| 26.9% |
|    6 | RiskParity            |   6.16% |  0.54  | -14.76%  | 52.7%| 12.6% |

### No-fee results (cost drag isolated)

| Strategy              | CAGR    | Sharpe | MaxDD    |
|-----------------------|--------:|-------:|---------:|
| EqualWeightUniverse   |  28.38% |  1.18  | -25.21%  |
| TopKByScore           |  16.94% |  0.80  | -22.49%  |
| Momentum3M            |  15.04% |  0.66  | -30.81%  |
| BuyAndHold (SPY)      |  14.30% |  1.10  | -13.18%  |
| Random                |  22.70% |  0.86  | -31.31%  |
| RiskParity            |   7.33% |  0.62  | -14.51%  |

### What we learn from this

1. **Cost drag is non-trivial for the high-turnover strategies.**
   - TopKByScore loses ~200 bps of CAGR to fees (16.94 % → 14.96 %).
   - Random loses ~820 bps (22.70 % → 14.50 %) — the seeded RNG flips
     positions on nearly every rebalance, so 10 bps × 2 legs × 131
     weeks ≈ 26 % annual fee drag is plausible.
   - BuyAndHold is nearly unchanged (only one round-trip at the
     start), so its 14.20 % CAGR is the realistic buy-and-hold return.

2. **The 27-symbol universe + weekly rebalancing beats every narrow
   K=3 selection.** `EqualWeightUniverse` wins because (a) it
   invests in all 27 names, and (b) the universe contains strong
   winners (NVDA, AMD, AAPL, MSFT) over the 2024-06 → 2026-12 window.

3. **`RiskParity` produces lower Sharpe than BuyAndHold.** The 30-day
   inverse-vol ranker concentrates into low-vol names; over this
   bull-market window that hurt CAGR.  In a sideways or down market
   the same strategy would likely outperform — Stage E's wider /
   different-period tests will confirm.

4. **`TopKByScore` is still partial-replay.** As noted in the Stage C
   hand-off, it currently uses 50 % momentum + 50 % quality because
   the historical cache lacks the inputs for the other Stage A
   sub-scores.  Stage 4B will restore the full Stage A weights.

5. **`BuyAndHold (SPY)` is the cleanest baseline.** Its 14.20 %
   CAGR / 1.09 Sharpe with a -13.18 % max drawdown is a strong
   benchmark — beating it on Sharpe (the primary risk-adjusted
   metric) is the goal of every active strategy.

## 3. Universe expansion (Stage B → Stage D)

The Stage B canonical backfill covered 10 symbols (NVDA, AMD, MSFT,
GOOGL, AVGO, TSM, SPY, QQQ, BTC, ETH).  Stage D's canonical run
covers the full Phase 4A config universe:

- **14 stocks**: AAPL, MSFT, GOOGL, AMZN, META, NVDA, AMD, AVGO, TSM, JPM, XOM, JNJ, UNH, LLY.
- **8 ETFs**: SPY, QQQ, VOO, VTI, DIA, IWM, XLK, AGG.
- **5 cryptos**: COIN:bitcoin, COIN:ethereum, COIN:solana, COIN:binancecoin, COIN:cardano.

Total 27 symbols.  The historical DB grew from 3.5 MiB (10 assets)
to 11.29 MiB (27 assets); 57 manifests total.  Coverage limitations
remain from Stage B §8 — no adjusted prices, crypto capped at 180
days, TSM fundamentals empty.

## 4. Validation — test results

```
$ conda run -n amazon-research python -m pytest tests/unit -m "not network"
332 passed, 5 deselected in 180.36s (0:03:00)
```

Tests added in Stage D (10 new):

| File | Tests | Covers |
|---|---:|---|
| `tests/unit/test_backtest_stage_d.py` | 10 | EqualWeightUniverse picks all; RiskParity ranks low-vol first + missing-history scores zero; built-in registry; strategy_by_name lookup (incl. BuyAndHold symbol override + unknown error); run_comparison produces 8-row + 12-row outputs; per-strategy persistence naming; idempotent overwrite |

The Stage C test suite (322 tests) still passes after Stage D — no
regressions.

## 5. Performance / storage

- Stage D canonical run: 12 rows (6 strategies × with + no-fee),
  27 symbols × 131 weekly rebalances, ~30 seconds wall-clock.
- Operational DB (`data/monitor.sqlite`): 774 KiB after Stage C →
  1.4 MiB after Stage D (12 `backtest_runs` rows + ~7,800
  `backtest_signals` + ~1,500 `backtest_positions`).
- Historical DB (`data/historical.sqlite`): 11.29 MiB after the
  27-symbol backfill.

## 6. Limitations / open items (for Stage E)

1. **No statistical significance test yet.** Stage E adds a
   paired-bootstrap or Welch's t-test on the metric differences so
   the supervisor can tell whether the 28.20 % vs 14.96 % gap is
   real or just window luck.
2. **Single window.** Stage E will run the comparison across
   multiple windows (2020-2022, 2022-2024, 2024-2026) to test
   stability.
3. **No equity-curve time series persisted.** Stage G will
   reconstruct the curve from `backtest_signals` + `backtest_positions`
   for the dashboard.
4. **`TopKByScore` is partial-replay** (50 % momentum + 50 %
   quality).  Stage 4B will restore the full Stage A weights.
5. **No adjusted prices** in OHLCV; Stage 4B scope.
6. **TSM has no fundamentals** (foreign issuer); ETFs have no
   sub-scores beyond momentum.

## 7. Handoff — what the next stage receives

- `src/monitor/research/backtest/signal.py` — new
  `volatility_over_window(...)` primitive + private
  `_daily_log_returns(...)` helper.
- `src/monitor/research/backtest/strategies.py` — new
  `EqualWeightUniverse`, `RiskParity`, `BUILTIN_STRATEGIES` registry,
  `strategy_by_name(...)` resolver.
- `src/monitor/research/backtest/event_loop.py` — `PeriodRecord.ranking`
  field captures the `SignalResult` per rebalance (so the runner
  doesn't re-run strategies during persistence; pre-fix this was
  O(universe × periods × strategies) and would have scaled badly
  with the 27-symbol universe).
- `src/monitor/research/backtest/runner.py` — new `run_comparison(...)`
  with per-strategy persistence keys.
- `scripts/run_comparison.py` — CLI driver.
- `docs/PHASE_4D_COMPARISON_REPORT.json` — the canonical report
  with 12 metric rows.
- `docs/PHASE_4D_COMPARISON_TRANSCRIPT.txt` — run log.
- `docs/PHASE_4D_BACKFILL_REPORT.json` — coverage of the 27
  symbols.
- 10 new unit tests; 332 total passing.

Stage E can now compute paired-bootstrap CIs on the CAGR / Sharpe
gaps and add a multi-window stability test.

---

**Awaiting supervisor approval before Stage E.**
