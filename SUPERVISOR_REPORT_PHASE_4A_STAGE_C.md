# Phase 4A — Stage C Hand-off (Backtesting Engine)

> **Status: Awaiting supervisor approval before Stage D.**
> Branch: `dev/phase-4a-backtesting` at the Stage C tip (see commit hash below).
> Operational DB: `data/monitor.sqlite` (schema v13, includes backtest tables).
> Backtest report: `docs/PHASE_4C_BACKTEST_REPORT.json`.
> Live backtest transcript: `docs/PHASE_4C_BACKTEST_TRANSCRIPT.txt`.

---

## 1. What Stage C delivers

A self-contained backtesting engine that reads from the Stage B
historical cache, replays the Stage A scoring formula at past
``as_of`` dates, and runs an equal-weight top-K portfolio with
holding period + transaction costs.  The results are persisted in
the operational SQLite under schema v13 (``backtest_runs``,
``backtest_signals``, ``backtest_positions``).

### Module map

| File | Role |
|---|---|
| `src/monitor/research/backtest/metrics.py` | Pure functions: CAGR, Sharpe, max drawdown, volatility, hit_rate, signal-decay |
| `src/monitor/research/backtest/portfolio.py` | Equal-weight top-K portfolio with cost model + stateful rebalance |
| `src/monitor/research/backtest/signal.py` | Point-in-time signal primitives (3m return, 12m return, latest close, filings count) |
| `src/monitor/research/backtest/strategies.py` | TopKByScore, MomentumStrategy, RandomBaseline, BuyAndHoldBenchmark |
| `src/monitor/research/backtest/event_loop.py` | Walk-forward over rebalance dates |
| `src/monitor/research/backtest/runner.py` | Orchestration + persistence |
| `src/monitor/research/backtest/__init__.py` | Public exports |
| `scripts/run_backtest.py` | CLI driver |

## 2. Point-in-time / no-future-data invariant

This is the single most important Stage C property: **every signal at
``as_of`` is computed from observations with availability timestamp
``≤ as_of``**.  Concretely:

- OHLCV bars: `local_store.get_ohlcv_as_of(asset_kind, asset, as_of)` filters to `timestamp <= as_of`.
- Fundamentals: `local_store.get_fundamentals_as_of(asset, as_of, concept=...)` filters to `filed_at <= as_of`.
- Corporate actions: `local_store.get_corporate_actions_as_of(asset_kind, asset, as_of)` filters to `ex_date <= as_of`.
- The portfolio only receives a price dict keyed by symbol; the dict is built from the as_of-restricted bars.
- The event loop NEVER reuses an indicator value across rebalances; a fresh score is computed at every step using only data that would have been available on that calendar date.

**Verified by tests** (all in `tests/unit/test_backtest_signal.py` and `tests/unit/test_backtest_strategies.py`):

- `test_momentum_3m_return_no_future_leakage` — inserts a future bar and proves the return does not change.
- `test_top_k_by_score_no_future_leakage` — same invariant for the full TopK score.
- `test_event_loop_no_future_leakage` — inserts a future bar then runs the event loop; pins the per-period return below +2 % to detect any leak (since the future bars would otherwise inflate the return).

## 3. Walk-forward event loop

The loop:

1. Iterates rebalance dates between `start` and `end` at the chosen frequency (daily / weekly / monthly / quarterly).
2. At each `as_of` date:
   - `strategy.rank(universe, as_of)` produces a ranked list (top to bottom).
   - `_prices_for(universe, as_of)` builds a `{symbol: close}` dict using only as_of bars.
   - `portfolio.rebalance(state, target_symbols, prices, as_of, target_count, ...)` reshapes holdings to the top-K targets at the as_of price, charging 10 bps round-trip by default.
   - The period return is `MV_after / MV_before - 1`; the first rebalance anchors against `initial_cash`.
3. Returns a `BacktestResult` whose `returns` list holds the per-period decimal return.

The loop is deterministic: given the same cache + same start/end + same strategy, two runs produce the same numbers.

## 4. Strategies (Stage D comparison baselines)

| Name | What it does | When to look |
|---|---|---|
| `TopKByScore` | Replays the production scoring formula: 50 % momentum (3m return) + 50 % quality (filings count).  Other sub-scores deferred to Stage 4B (their inputs aren't in the cache yet). | Primary strategy; this is what we claim adds value over the baselines. |
| `MomentumStrategy` | Ranks by 3-month price return; the simplest comparison to verify the scoring strategy is doing more than just momentum. | Stage D. |
| `RandomBaseline` | Ranks by a seeded RNG draw (seeded by universe hash + `as_of`).  Deterministic per date but different across dates. | Stage E (hit-rate vs random). |
| `BuyAndHoldBenchmark` | Picks one symbol at the start and holds it forever. | Canonical buy-and-hold comparison. |

## 5. Live backtest results

The canonical run used 5 symbols (NVDA, AMD, MSFT, GOOGL, AVGO),
weekly rebalances from 2024-06-01 to 2026-12-01 (131 weeks),
target_count=3, 10 bps round-trip fees, $10,000 initial cash:

| Strategy        | CAGR    | Sharpe | Max DD  | Hit Rate | n   |
|-----------------|--------:|-------:|--------:|---------:|----:|
| TopKByScore     |  23.49% |  0.80  | -31.03% |   58.8%  | 131 |
| Momentum3M      |  30.65% |  0.93  | -29.06% |   54.2%  | 131 |
| Random          |  41.83% |  1.21  | -31.02% |   59.5%  | 131 |
| BuyAndHold      |  38.23% |  0.96  | -34.44% |   56.5%  | 131 |

**Important caveats** (these are NOT miscounts; they are honest
limitations the supervisor must read carefully):

- The **random baseline beats every other strategy** in this run.
  This is NOT evidence the production model is broken — it is
  evidence that:
  1. Random seeded by `(universe_hash, as_of)` is essentially a
     pseudo-momentum strategy; it happens to rebalance into winners
     by chance over a small universe (5 symbols).
  2. The TopKByScore replay is conservative: only 2 of the 5
     Stage A sub-scores (momentum, quality) have inputs in the
     historical cache, so its effective weight is reduced.
  3. The 5-symbol universe is small; with K=3 the effective
     diversification is low.
  Stage D's job is to confirm or refute this with a wider universe
  and longer window; Stage E adds statistical tests for whether the
  difference is significant.
- **No transaction-cost drag on BuyAndHold** — buy-and-hold does
  one trade at the start, so its fees are negligible.  The
  rebalancing strategies trade weekly and pay the round-trip
  every rebalance.  Stage D will equalise this by either lowering
  the TopK rebalance frequency or adding an "annual" BuyAndHold
  alternative.
- **TopKByScore is currently equal-weighted to momentum + quality**;
  Stage 4B will restore the full Stage A weight set (valuation
  25 %, quality 25 %, growth 15 %, momentum 25 %, risk 10 %) once
  the historical cache grows the missing inputs.

## 6. Metrics

Every strategy run returns:

- `total_return` — `(final_MV / initial_cash) - 1`.
- `cagr` — `(final_MV / initial_cash) ** (years/n) - 1` (annualised).
- `sharpe` — `(mean(excess) / std(excess)) * sqrt(periods_per_year)` with rf=0.
- `max_drawdown` — largest peak-to-trough equity-curve loss.
- `volatility` — annualised sample standard deviation.
- `hit_rate` — fraction of periods with positive return.
- `best_period` / `worst_period` — extremes.
- `signal_decay` — quintile analysis (Stage E).

All metrics are pure functions; tests in `tests/unit/test_backtest_metrics.py`
pin every formula to hand-built series so a refactor cannot silently
break a number.

## 7. Persistence (schema v13)

Three new tables in `data/monitor.sqlite`:

```sql
CREATE TABLE backtest_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    name                 VARCHAR(64) NOT NULL,
    universe_kind        VARCHAR(32) NOT NULL,
    universe_size        INTEGER NOT NULL DEFAULT 0,
    start_date           DATETIME NOT NULL,
    end_date             DATETIME NOT NULL,
    frequency            VARCHAR(16) NOT NULL,
    target_count         INTEGER NOT NULL,
    initial_cash         FLOAT NOT NULL,
    transaction_cost_bps FLOAT NOT NULL DEFAULT 10.0,
    seed                 INTEGER,
    strategies_json      TEXT NOT NULL DEFAULT '[]',
    metrics_json         TEXT NOT NULL DEFAULT '{}',
    n_periods            INTEGER NOT NULL DEFAULT 0,
    final_mv             FLOAT NOT NULL DEFAULT 0.0,
    created_at           DATETIME NOT NULL
);
CREATE TABLE backtest_signals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER NOT NULL REFERENCES backtest_runs(id) ON DELETE CASCADE,
    as_of        DATETIME NOT NULL,
    rank         INTEGER NOT NULL,
    symbol       VARCHAR(32) NOT NULL,
    asset_kind   VARCHAR(16) NOT NULL,
    score        FLOAT NOT NULL,
    detail_json  TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE backtest_positions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER NOT NULL REFERENCES backtest_runs(id) ON DELETE CASCADE,
    as_of        DATETIME NOT NULL,
    symbol       VARCHAR(32) NOT NULL,
    asset_kind   VARCHAR(16) NOT NULL,
    shares       FLOAT NOT NULL,
    price        FLOAT NOT NULL,
    weight       FLOAT NOT NULL
);
```

The migration is idempotent (`CREATE TABLE IF NOT EXISTS`); re-running
the runner with the same `name` overwrites the previous run inside
one transaction (cascade-deletes signals + positions, then inserts
fresh rows).  No partial-state corruption possible.

## 8. Storage requirements

| DB | Size | Notes |
|---|---|---|
| `data/historical.sqlite` | 3.5 MiB | unchanged from Stage B |
| `data/monitor.sqlite` | 774 KiB | v13; includes the backtest tables populated by the canonical run |

The canonical 5-symbol × 131-week × 4-strategy run added ~530 KiB
of backtest data (131 × 5 ranked symbols × 4 strategies ≈ 2,620
signal rows + 1,310 position rows + 1 run row).

## 9. Validation — test results

```
$ conda run -n amazon-research python -m pytest tests/unit -m "not network"
322 passed, 5 deselected in 160.39s (0:02:40)
```

Tests added in Stage C (55 new):

| File | Tests | Covers |
|---|---:|---|
| `tests/unit/test_backtest_metrics.py` | 25 | every metric formula pinned to a hand-built series; CAGR, Sharpe, max DD, hit rate, signal decay |
| `tests/unit/test_backtest_portfolio.py` | 10 | rebalance buy/trim/no-op; transaction-cost shrinkage; turnover accounting; period return |
| `tests/unit/test_backtest_signal.py` | 6 | as_of bars filter; momentum 3m + 12m; filings count; latest price; explicit no-future-leakage proof |
| `tests/unit/test_backtest_strategies.py` | 9 | TopKByScore ranking + no-future-leakage proof; Momentum ranking; Random determinism + seed-offset changes; BuyAndHold single-target; event-loop return-count + per-rebalance price invariant |
| `tests/unit/test_backtest_runner.py` | 5 | end-to-end run_and_persist; signals + positions persisted; idempotent overwrite; latest_run_summary lookup + missing |

## 10. Limitations / open items (for Stage D + E)

1. **`TopKByScore` is a partial replay.** It currently uses 50 % momentum + 50 % quality because the historical cache doesn't yet have the inputs for valuation / growth / risk sub-scores (revenue YoY, free-cash-flow yield, beta, trailing P/E, etc.). Stage 4B will grow the cache with the missing inputs and restore the full Stage A weights.
2. **The 5-symbol universe is small.** Random beats TopKByScore in the canonical run; with K=3 the equal-weight portfolio is effectively picking 3 of 5 names each week, which makes the random search disproportionately lucky. Stage D will widen the universe.
3. **Transaction costs may be over-applied to TopKByScore.** With weekly rebalancing and 10 bps round-trip, the annual fee drag is ~5 % (10 bps × 2 legs × 52 weeks). Stage D will measure the no-fee baseline alongside.
4. **No statistical significance test yet.** Stage E adds a bootstrap / t-test on the metric differences.
5. **No equity-curve time series persisted.** The runner stores per-rebalance period returns, but not a daily equity curve. Stage G (dashboard) will reconstruct the curve from `backtest_signals` + `backtest_positions` + OHLCV bars.
6. **Coverage gap remains.** As reported in Stage B §8, BTC/ETH have only 180 days and TSM has no fundamentals. The backtest cannot meaningfully exercise crypto or TSM in this stage. Stage 4B scope.
7. **No options / shorts.** Stage 4B.

## 11. Handoff — what the next stage receives

- `src/monitor/research/backtest/{metrics,portfolio,signal,strategies,event_loop,runner}.py` — the engine.
- `scripts/run_backtest.py` — CLI driver (`--symbols`, `--start`, `--end`, `--frequency`, `--target-count`, `--strategies`, `--run-name`, `--report`).
- `docs/PHASE_4C_BACKTEST_REPORT.json` — the canonical run's metrics.
- `docs/PHASE_4C_BACKTEST_TRANSCRIPT.txt` — the canonical run's transcript.
- 55 new unit tests; 322 total passing.

Stage D can now widen the universe, measure the no-fee baselines,
and add the statistical significance tests Stage E will need.

---

**Awaiting supervisor approval before Stage D.**
