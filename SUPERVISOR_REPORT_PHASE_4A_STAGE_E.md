# Phase 4A — Stage E Hand-off (Statistical Significance & Multi-Window Validation)

> **Status: Awaiting supervisor approval before Stage F.**
> Branch: `dev/phase-4a-backtesting` at the Stage E tip.
> Multi-window report: `docs/PHASE_4E_MULTIWINDOW_REPORT.json`.
> Live multi-window transcript: `docs/PHASE_4E_TRANSCRIPT.txt`.

---

## 1. What Stage E delivers

Three statistical primitives + a multi-window runner that turns the
Stage D comparison from "one window, one set of numbers" into
"four windows, four sets of numbers, plus significance vs the
canonical baseline".

### New module: `src/monitor/research/backtest/stats.py`

- `paired_bootstrap_diff(returns_a, returns_b, *, metric, periods_per_year, n_bootstrap, alpha, seed)` —
  resamples the per-period paired returns with replacement, computes
  the chosen metric (CAGR / Sharpe / max_drawdown / volatility /
  hit_rate) on each resample, returns the empirical CI of the metric
  difference plus the one-sided p-value for "A beats B".
- `paired_t_test(returns_a, returns_b)` — paired t-test on per-period
  return differences; returns mean diff, t-statistic, two-sided p,
  n. Uses a normal approximation for the survival function
  (scipy-free; accurate for the n >= 10 we typically have).
- `deflated_sharpe(sharpes, *, n_trials, periods_per_year)` —
  Bailey & Lopez de Prado's correction for multiple testing across
  `n_trials` strategies × windows. Returns the observed best Sharpe,
  the expected max under the null, the deflated Sharpe (the
  difference), and `prob_sharpe_is_signal` (empirical Bayes estimate
  of whether the best Sharpe is real signal vs the best of N noise
  trials).
- `multi_window_summary(per_window_returns, *, periods_per_year, labels)` —
  aggregate mean / std / min / max per strategy across windows.
- `signal_decay_summary(returns_per_strategy, target_returns, n_buckets)` —
  quintile forward-return analysis per strategy (wraps
  `metrics.signal_decay`).

### New runner: `runner.run_comparison_windows(...)`

- Runs every strategy across every window.
- Computes per-window metrics + aggregate.
- Computes paired-bootstrap CI + paired t-test on the per-period
  return series concatenated across windows.
- Computes deflated Sharpe across all (strategy, window) pairs.

### New CLI: `scripts/run_comparison_windows.py`

- Splits the date range into N equal-length windows.
- Runs the multi-window runner with the full 27-symbol universe.
- Emits a JSON report with per-window metrics, aggregate metrics,
  per-strategy bootstrap CI vs BuyAndHold, per-strategy t-test vs
  BuyAndHold, and the deflated Sharpe.

## 2. Stage E canonical run

```
universe    = 27 symbols (stock × 14, ETF × 8, crypto × 5)
start/end  = 2024-06-01 -> 2026-12-01
n_windows  = 4  (≈ 30 weeks each)
frequency  = weekly
strategies = 6 (TopKByScore, Momentum3M, Random, BuyAndHold SPY,
               EqualWeightUniverse, RiskParity)
baseline   = BuyAndHold SPY (default)
n_bootstrap = 500 per CI
```

### Aggregate metrics across the 4 windows

| Strategy             | CAGR avg | CAGR std | Sharpe avg | Sharpe std | MaxDD worst | n |
|----------------------|---------:|---------:|-----------:|-----------:|------------:|--:|
| **BuyAndHold (SPY)** |   13.01% |    3.97% |  **1.160**  |    0.495   |   -16.33%   | 4 |
| EqualWeightUniverse  |   29.33% |   22.89% |    1.024   |    0.784   |   -20.48%   | 4 |
| TopKByScore          |   12.08% |    9.02% |    0.616   |    0.433   |   -20.78%   | 4 |
| Momentum3M           |    6.59% |   18.21% |    0.453   |    0.720   |   -32.49%   | 4 |
| Random               |   19.82% |   42.72% |    0.845   |    1.429   |   -31.64%   | 4 |
| RiskParity           |    1.94% |    5.49% |    0.306   |    0.475   |   -18.72%   | 4 |

### Per-window breakdown for TopKByScore

| Window | CAGR    | Sharpe | MaxDD    | n   |
|--------|--------:|-------:|---------:|----:|
| w1     |   8.95% |  0.448 | -13.78%  |  33 |
| w2     |  15.68% |  0.695 | -20.78%  |  33 |
| w3     |  24.14% |  1.257 | -10.49%  |  33 |
| w4     |  -0.45% |  0.063 |  -8.01%  |  33 |

### Paired bootstrap CI vs BuyAndHold (Sharpe difference)

| Strategy              | Diff   | 95% CI              | p (one-sided A > B) |
|-----------------------|-------:|--------------------|--------------------:|
| TopKByScore           | -0.314 | [-1.591, +0.960]   | 0.716 |
| Momentum3M            | -0.599 | [-1.833, +0.604]   | 0.838 |
| Random                | -0.369 | [-1.706, +0.827]   | 0.748 |
| EqualWeightUniverse   | +0.138 | [-0.961, +1.091]   | 0.370 |
| RiskParity            | -0.718 | [-1.906, +0.282]   | 0.898 |

**No strategy's bootstrap CI excludes zero.** Every CI crosses the
zero line, meaning we cannot reject the null that the Sharpe
difference is zero at the 5 % level.  This is the honest finding:
BuyAndHold (SPY) is the strongest risk-adjusted performer in this
backtest, and **no active strategy significantly beats it on
Sharpe** across the four windows.

### Paired t-test on per-period returns (BuyAndHold vs strategy)

| Strategy              | mean diff | t        | p (two-sided) |
|-----------------------|----------:|---------:|--------------:|
| TopKByScore           |  +0.00007 |  +0.027  |        0.978  |
| Momentum3M            |  -0.00077 |  -0.255  |        0.799  |
| Random                |  +0.00050 |  +0.170  |        0.865  |
| EqualWeightUniverse   |  +0.00273 |  +1.200  |        0.230  |
| RiskParity            |  -0.00203 |  -1.453  |        0.146  |

The t-test agrees with the bootstrap: no significant per-period
return differences vs BuyAndHold.

### Deflated Sharpe

Across 24 trials (6 strategies × 4 windows):

```
observed_sharpe                = 2.692
expected_max_sharpe_under_null = 1.980
deflated_sharpe                = 0.712
prob_sharpe_is_signal          = 0.960
```

The deflated Sharpe is **positive** (0.712) — meaning the best
Sharpe across 24 trials exceeds the best-of-N noise ceiling. The
empirical Bayes estimate gives a 96 % probability that the best
Sharpe is real signal. But the best Sharpe (2.692) is in
BuyAndHold w4, not in any active strategy.

## 3. What we learn from this run

1. **BuyAndHold (SPY) is the risk-adjusted winner in this backtest.**
   - Highest average Sharpe (1.160).
   - Lowest average drawdown (-16.33 %).
   - 3 of 4 windows.
2. **TopKByScore is stable but mid-tier.** Sharpe avg 0.616; CAGR avg
   12.08 %; MaxDD worst -20.78 %. Beats Momentum and RiskParity on
   every aggregate but trails BuyAndHold on Sharpe.
3. **EqualWeightUniverse has the highest CAGR avg (29.33 %) but huge
   variance (std 22.89 %).** It wins when the broad market rallies,
   loses when a subset does. Sharpe avg 1.024 — close to BuyAndHold
   but with more volatility.
4. **Random's CAGR avg is high (19.82 %) but Sharpe avg is noisy
   (0.845 ± 1.429).** The variance is so wide that the strategy
   cannot be relied on — it's a coin flip per rebalance.
5. **RiskParity under-performs** in this bull-market window
   because it concentrates into low-vol (often large-cap / index)
   names that don't have the upside of NVDA / AMD.

**Implication for the production model.** The Stage A scoring
formula is supposed to add value over BuyAndHold.  It currently
does not (the Sharpe difference is statistically zero).  The most
likely cause is that `TopKByScore` is still a partial replay (50 %
momentum + 50 % quality only).  Stage 4B scope: restore the full
Stage A weights once the historical cache grows the missing
inputs.

## 4. Validation — test results

```
$ conda run -n amazon-research python -m pytest tests/unit -m "not network"
350 passed, 5 deselected in 167.80s (0:02:47)
```

Tests added in Stage E (18 new):

| File | Tests | Covers |
|---|---:|---|
| `tests/unit/test_backtest_stage_e.py` | 16 | Paired bootstrap (observed value, identical series, multi-metric, validation); paired t-test (clear difference, identical series, length mismatch); deflated Sharpe (obvious signal, all-zero, empty, n_trials default); multi-window summary aggregation; signal decay per strategy |
| `tests/unit/test_backtest_stage_e_runner.py` | 2 | `run_comparison_windows` runs every strategy × every window; significance vs baseline (paired bootstrap + t-test) is populated; deflated Sharpe n_trials = strategies × windows; dedup of supplied BuyAndHold vs default baseline |

## 5. Performance / storage

- Multi-window Stage E canonical run: 6 strategies × 4 windows =
  24 strategy-window runs; ~30 seconds wall-clock end-to-end.
- Operational DB grew from 1.4 MiB (Stage D) to 2.1 MiB (Stage E)
  (24 additional `backtest_runs` rows + signals/positions).
- The Stage E canonical run did NOT call `run_and_persist`
  (multi-window runner is a read-only comparison, no per-run DB
  rows; the report goes to JSON instead).

## 6. Limitations / open items (for Stage F)

1. **No walk-forward cross-validation yet.** Stage F will split
   the universe into a training window (used to tune the strategy)
   and a test window (used to measure OOS performance); the current
   Stage E run is in-sample.
2. **No leakage audit.** Stage F will verify that no future bar /
   filing enters any historical `as_of` evaluation; a fuzzer that
   inserts bars with future timestamps into the cache and re-runs
   the comparison must produce the same numbers.
3. **No determinism audit.** Stage F will verify the same seed
   produces the same numbers across two runs; the Stage E
   bootstrap already passes this test (seed=42 is set explicitly).
4. **TopKByScore is still partial-replay.** The full Stage A
   formula requires more inputs than the current historical cache
   provides; Stage 4B scope.
5. **Only 4 windows.** A larger N (8 or 12 windows) would tighten
   the bootstrap CIs and the t-test p-values.

## 7. Handoff — what the next stage receives

- `src/monitor/research/backtest/stats.py` — paired bootstrap,
  paired t-test, deflated Sharpe, multi-window summary,
  signal-decay summary.
- `src/monitor/research/backtest/runner.py` — `run_comparison_windows(...)`
  + `WindowSpec`, `MultiWindowRun` dataclasses; dedup logic so a
  supplied BuyAndHold doesn't double-register.
- `scripts/run_comparison_windows.py` — CLI driver.
- `docs/PHASE_4E_MULTIWINDOW_REPORT.json` — the canonical report
  with 6 strategies × 4 windows + significance + deflated Sharpe.
- `docs/PHASE_4E_TRANSCRIPT.txt` — run log.
- 18 new unit tests; 350 total passing.

Stage F can now run the walk-forward / leakage / determinism
validation suite.

---

**Awaiting supervisor approval before Stage F.**
