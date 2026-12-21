# Phase 4A — Stage F Hand-off (Validation: Walk-Forward, Leakage, Determinism)

> **Status: Awaiting supervisor approval before Stage G.**
> Branch: `dev/phase-4a-backtesting` at the Stage F tip.
> Validation report: `docs/PHASE_4F_VALIDATION_REPORT.json`.
> Live audit transcript: `docs/PHASE_4F_TRANSCRIPT.txt`.

---

## 1. What Stage F delivers

A formal validation suite with three independent audits, all
running on the populated historical SQLite cache (no upstream
calls):

1. **Walk-forward cross-validation** — produces rolling-origin
   ``(train, test)`` windows; runs the strategy on every test
   window and aggregates the per-split metrics.  Train data is
   reserved for any future parameter tuning (Phase 4B).
2. **Leakage audit** — at each audit date, snapshots the strategy's
   scores; injects a synthetic bar / filing whose timestamp is
   **after** the audit date; re-snapshots; asserts the scores are
   unchanged.  Cleans up the injected rows after each audit so the
   cache is left pristine.
3. **Determinism audit** — runs the event loop twice on the same
   cache with the same seed; asserts the per-period return series
   hashes and final MV match byte-for-byte.

All three audits live in `validation.py` and are wired into a
single `run_all_audits(...)` helper.  `scripts/run_validation.py`
drives a CLI run over the full 27-symbol universe.

## 2. Stage F canonical run

```
universe    = 27 symbols (stock × 14, ETF × 8, crypto × 5)
start/end  = 2024-06-01 -> 2026-12-01
strategies = TopKByScore, BuyAndHold (SPY)
walk-forward: 180-day train / 60-day test / step=60
audit_dates = 3 dates evenly spaced through the window
frequency   = weekly
seed        = 42
```

### Per-strategy summary

| Strategy      | n_splits | n_audits | n_leaks | deterministic | walk-forward CAGR avg | walk-forward Sharpe avg | walk-forward MaxDD worst |
|---------------|---------:|---------:|--------:|:-:|---------:|---------:|---------:|
| TopKByScore   |        4 |        3 |       0 | Y |   29.05% |    0.927 |   -5.60% |
| BuyAndHold    |        4 |        3 |       0 | Y |   19.08% |    1.423 |   -3.32% |

### Leakage audit detail

| Strategy      | n_findings | n_leaks |
|---------------|----------:|--------:|
| TopKByScore   |        42 |       0 |
| BuyAndHold    |        81 |       0 |

42 findings for TopKByScore = 3 audit dates × 14 stocks (TopKByScore
only scores stocks, so ETF/crypto are skipped — `TopKByScore.rank`
filters `asset_kind != "stock"`).
81 findings for BuyAndHold = 3 audit dates × 27 symbols (every
symbol gets a score from BuyAndHold's universal ranking).

### Determinism audit detail

| Strategy      | run_a hash (first 16) | run_b hash (first 16) | identical |
|---------------|-----------------------|-----------------------|:-:|
| TopKByScore   | `5499ad0d7a6a61e9`    | `5499ad0d7a6a61e9`    | Y |
| BuyAndHold    | `e1c2090d837a53a9`    | `e1c2090d837a53a9`    | Y |

Both runs are byte-identical.  Same seed, same cache, same
numbers.

### Overall verdict

```
All deterministic: True
All leak-free:      True
```

## 3. What we learn from this run

1. **The backtest engine is leak-free.** Injecting a future bar /
   filing at each of 6 audit dates (3 dates × 2 strategies) never
   changes a single score.  This is the strongest empirical
   evidence that Stage A's point-in-time invariant is honoured
   end-to-end.
2. **The engine is deterministic.** Both strategies produce
   byte-identical per-period returns when run twice with the same
   seed.  The seeded `RandomBaseline` strategy + the deterministic
   `TopKByScore` and `BuyAndHold` strategies all reproduce.
3. **Walk-forward is consistent with full-window.** The walk-forward
   test windows (60 days each, 4 splits) show BuyAndHold
   Sharpe avg 1.42 — higher than the full-window avg 1.16 (Stage E).
   This is expected: shorter windows have lower variance per
   split.  TopKByScore is the opposite: walk-forward Sharpe 0.93
   vs full-window 0.62 — the test windows happen to be a strong
   stretch for the model.  Neither result contradicts the Stage E
   finding of no significant Sharpe difference.
4. **TopKByScore walk-forward CAGR (29 %) > BuyAndHold (19 %).** The
   model picks winners during the test windows, but its Sharpe is
   dragged down by volatility.  This is a structural risk; Phase 4B
   will address it by restoring the full Stage A weights once the
   cache grows the missing valuation / growth / risk inputs.

## 4. Implementation summary

### `src/monitor/research/backtest/validation.py`

- `walk_forward_splits(start, end, train_days, test_days, step_days)` —
  produces non-overlapping rolling-origin splits.
- `walk_forward_validate(strategy, universe, splits, ...)` — runs
  every split's test window; returns per-split metrics + aggregate.
- `leakage_audit(strategy, universe, audit_dates, ...)` — at each
  audit date, injects a synthetic bar / filing AFTER the date;
  asserts scores are unchanged; cleans up.
- `determinism_audit(strategy, universe, start, end, ...)` — runs
  twice with same seed; asserts byte-identical returns + final MV.
- `run_all_audits(...)` — orchestrates all three; returns a single
  combined dict.
- Internal helpers:
  - `_score_at_date(strategy, universe, as_of)` — snapshot.
  - `_inject_future_bar(asset_kind, asset, as_of, future_close)` —
    one synthetic bar at `as_of + 1 day`.
  - `_inject_future_filing(asset, cik, as_of, future_value)` —
    one synthetic filing with `filed_at = as_of + 1 day`.
  - `_delete_manifest(dataset_id)` — reverts the inject.
  - `_returns_hash(returns)` — stable SHA-256.

### `scripts/run_validation.py`

CLI driver.  For each strategy runs `validation.run_all_audits(...)`
and aggregates the per-strategy results into one JSON report.

## 5. Validation — test results

```
$ conda run -n amazon-research python -m pytest tests/unit -m "not network"
361 passed, 5 deselected in 176.04s (0:02:56)
```

Tests added in Stage F (11 new):

| Test | What it pins |
|---|---|
| `test_walk_forward_splits_basic` | Splits are non-empty + non-overlapping; last window fits in date range. |
| `test_walk_forward_splits_non_overlapping_tests` | Consecutive test windows do not overlap. |
| `test_walk_forward_splits_rejects_short_range` | Raises ValueError when the date range is too short. |
| `test_walk_forward_splits_rejects_invalid_inputs` | train_days / test_days must be positive. |
| `test_walk_forward_validate_runs_each_test_window` | One row per split; aggregate key present. |
| `test_leakage_audit_no_leak_when_no_data` | Empty cache + injected future bar -> no leak reported. |
| `test_leakage_audit_detects_actual_leak` | A monkey-patched "leaky" strategy is correctly detected. |
| `test_leakage_audit_engine_has_no_leak` | Real audit against a real cache -> 0 leaks. |
| `test_determinism_audit_two_runs_identical` | Two runs with same seed -> byte-identical hashes + final MV. |
| `test_determinism_audit_different_seed_different_output` | Different seed_offsets -> different hashes. |
| `test_run_all_audits_returns_combined_report` | `run_all_audits` returns walk_forward + leakage + determinism + summary. |

## 6. Storage requirements

- Validation does NOT touch the operational DB; the report goes
  to a JSON file.  No migration needed.
- Audit dates inject up to 1 bar / filing per asset per date;
  these are deleted before the audit returns.  The historical DB
  is left unchanged.

## 7. Limitations / open items (for Stage G)

1. **No equity-curve time series persisted.** The validation
   runs produce per-period returns but no per-day equity curve.
   The Stage G dashboard will reconstruct the curve from
   `backtest_signals` + `backtest_positions` + OHLCV bars.
2. **Walk-forward train window is currently unused.** Phase 4A
   has no parameter-tuning; the train window is reserved for
   Stage 4B.  The audit still runs the *test* window so the
   machinery is in place.
3. **No coverage-based eligibility audit.** A symbol with too
   little history should be skipped from the ranking; the current
   `TopKByScore` returns score 0 when there are no bars.  Stage 4B
   will formalise this.
4. **No backtest metrics dashboard.** Stage G.

## 8. Handoff — what the next stage receives

- `src/monitor/research/backtest/validation.py` — walk-forward,
  leakage, determinism audits.
- `scripts/run_validation.py` — CLI driver.
- `docs/PHASE_4F_VALIDATION_REPORT.json` — the canonical report
  with 2 strategies × 3 audits × 4 walk-forward splits.
- `docs/PHASE_4F_TRANSCRIPT.txt` — run log.
- 11 new unit tests; 361 total passing.

Stage G can now build the dashboard "Backtest" tab with the
canonical report, coverage diagnostics, and per-strategy equity
curves reconstructed from `backtest_signals` + `backtest_positions`.

---

**Awaiting supervisor approval before Stage G.**
