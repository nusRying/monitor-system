# Phase 3B - WIP checkpoint: failing test inventory

> Branch: **`dev/phase-3b-intelligence-validation`**
> Base tip: `f96165a0da94bcca8056f01ee88fa029bc9e82ee` (commit message
> *"wip: phase 3b scaffold (research layer rewrite + regression
> corrections)"*)
> Date prepared: 2026-12-20

## 1. Why this file exists

The previous Phase 3B scaffold left the test suite in a partially broken
state. The supervisor explicitly forbade deleting, disabling or weakening
tests just to obtain a green run:

> "Update the obsolete tests to reflect the new API while preserving
> their original validation objectives. Do not delete, disable or weaken
> tests simply to achieve a passing result. The reduction from 159
> passing tests to 105 is not acceptable as a final result without
> explaining what happened to every removed or failing test."

This document is the audit. It lists every failing test, explains the
*root cause* (always an API drift between the rewritten source and the
older test that was written against the original Phase 3 surface), and
the *fix strategy* that preserves the test's original validation
objective.

## 2. Baseline

Running `python -m pytest tests/unit -v --tb=line` on the WIP commit:

```
collected 147 items

tests\unit\test_alerts.py ................                               [ 10%]
tests\unit\test_clean_import.py .                                        [ 11%]
tests\unit\test_dashboard.py ..................                          [ 23%]
tests\unit\test_dispatcher.py .......                                    [ 28%]
tests\unit\test_phase3_regression.py ..............                      [ 38%]
tests\unit\test_providers_live.py .....                                  [ 41%]
tests\unit\test_rate_limiter.py .....                                    [ 44%]
tests\unit\test_research_dashboard.py FFF..FF                            [ 49%]
tests\unit\test_research_indicators.py ........                          [ 55%]
tests\unit\test_research_lookahead.py ....                               [ 57%]
tests\unit\test_research_news.py ....                                    [ 60%]
tests\unit\test_research_providers.py .FFFFFFF                           [ 65%]
tests\unit\test_research_reports.py ....                                 [ 68%]
tests\unit\test_research_scanner.py FFF.F.                               [ 72%]
tests\unit\test_storage.py ..................                            [ 85%]
tests\unit\test_types.py .........                                       [ 91%]
tests\unit\test_worker.py .............                                  [100%]

16 failed, 131 passed, 1 warning in 25.83s
```

Counted by module:

| Module                       | Pass | Fail | Total |
| ---------------------------- | ---- | ---- | ----- |
| `test_alerts.py`             |  16  |   0  |  16   |
| `test_clean_import.py`       |   1  |   0  |   1   |
| `test_dashboard.py`          |  18  |   0  |  18   |
| `test_dispatcher.py`         |   7  |   0  |   7   |
| `test_phase3_regression.py`  |  14  |   0  |  14   |
| `test_providers_live.py`     |   5  |   0  |   5   |
| `test_rate_limiter.py`       |   5  |   0  |   5   |
| `test_research_dashboard.py` |   2  |   5  |   7   |
| `test_research_indicators.py`|   8  |   0  |   8   |
| `test_research_lookahead.py` |   4  |   0  |   4   |
| `test_research_news.py`      |   4  |   0  |   4   |
| `test_research_providers.py` |   1  |   7  |   8   |
| `test_research_reports.py`   |   4  |   0  |   4   |
| `test_research_scanner.py`   |   2  |   4  |   6   |
| `test_research_scoring.py`   |   -  |   -  |  0 (deleted) |
| `test_storage.py`            |  18  |   0  |  18   |
| `test_types.py`              |   9  |   0  |   9   |
| `test_worker.py`             |  13  |   0  |  13   |
| **Total**                    |**131**| **16** | **147** |

There is also a deleted test file: `tests/unit/test_research_scoring.py`
was removed in commit `f96165a` because it referred to old function
signatures. The supervisor explicitly forbids that. The file is restored
in this checkpoint.

## 3. Failing test inventory

### 3.1 `tests/unit/test_research_providers.py`

| Test                                  | Original objective                                                                                       | Failure                                                                                                                                       | Root cause                                                                                                                                                                                            | Fix strategy                                                                                                                                                                                                                |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_concept_for_known_metrics`      | Verifies a stable symbol->US-GAAP concept name map.                                                      | `AttributeError: module 'monitor.research.providers.sec_edgar' has no attribute 'concept_for'`                                                | WIP rewrite removed the module-level `CONCEPT_FOR` dict helper.                                                                                                                                       | Add a `concept_for(name: str) -> Optional[str]` mapping. Pure-data helper; no network. Test preserved verbatim.                                                                                                             |
| `test_metric_slug_normalises_special_chars` | Verifies a deterministic slug for the metric-fingerprint column.                                       | `AttributeError: module 'monitor.research.providers.sec_edgar' has no attribute 'metric_slug'`                                                | Same as above; helper was removed.                                                                                                                                                                    | Add a `metric_slug(name: str) -> str` helper. Pure-data; test preserved verbatim.                                                                                                                                          |
| `test_fetch_concept_handles_missing_units` | Empty `units` payload -> empty `rows` list.                                                              | `AttributeError: module 'monitor.research.providers.sec_edgar' has no attribute 'fetch_concept'`                                              | WIP rewrite renamed to `fetch_metric`. The original public function name was `fetch_concept`.                                                                                                         | Re-export `fetch_concept` as an alias for `fetch_metric`. Test preserved verbatim.                                                                                                                                         |
| `test_fetch_concept_parses_and_sorts` | Verifies that rows are sorted by `period_end` descending and a known payload is parsed.                   | Same `AttributeError`.                                                                                                                       | Same.                                                                                                                                                                                                 | Same alias export.                                                                                                                                                                                                          |
| `test_fetch_concept_skips_rows_with_missing_end` | Drops rows without `end`.                                                                                | Same.                                                                                                                                         | Same.                                                                                                                                                                                                 | Same.                                                                                                                                                                                                                       |
| `test_fetch_concept_skips_rows_with_non_numeric_val` | Drops rows where `val` is non-numeric.                                                                | Same.                                                                                                                                         | Same.                                                                                                                                                                                                 | Same.                                                                                                                                                                                                                       |
| `test_sec_edgar_rate_limited_propagates` | Verifies that 429 + `Retry-After` raises `SecEdgarRateLimited`.                                          | `AttributeError: '_RateLimiter' object has no attribute '_min_INTERVAL'. Did you mean: '_min_interval'?`                                     | The rewrite renamed `_min_interval` to `_min_INTERVAL` in `wait()` but kept `__init__`'s `_min_interval`. Typo in the rewritten code.                                                                  | Fix the case to match the attribute declared in `__init__`.                                                                                                                                                                |

### 3.2 `tests/unit/test_research_scanner.py`

| Test                                  | Original objective                                                                                       | Failure                                                                                                                                       | Root cause                                                                                                                                                                                            | Fix strategy                                                                                                                                                                                                                |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_scan_equity_universe_records_versions` | Verifies that scanning a tiny SEC-stubbed universe records `model_id='equity-v2'` and `is_active` paths. | `UnboundLocalError: cannot access local variable '_val' where it is not associated with a value`                                               | The test re-defines `_val` inside the test body without passing the `form` argument (and `FundamentalValue` is a frozen dataclass; missing required field crashes).                                    | Fix the test's `_val` helper to pass `form="10-Q"` and `source_url="..."` etc. Preserve the validation objective: `model_id == 'equity-v2'` and `is_active`.                                                                  |
| `test_scan_persists_with_model_version` | Snapshots round-trip `model_id` and `model_version`.                                                     | Same.                                                                                                                                         | Same.                                                                                                                                                                                                 | Same.                                                                                                                                                                                                                       |
| `test_ranking_is_reproducible`        | Two scans of identical inputs produce identical score-ordered results.                                    | `NameError: name '_val' is not defined`                                                                                                       | Same.                                                                                                                                                                                                 | Same.                                                                                                                                                                                                                       |
| `test_unknown_asset_kind_is_reported_as_skipped` | An unknown asset_kind results in a `ScanError`.                                                       | `NameError: name 'monkeypatch' is not defined`                                                                                                | The test uses `monkeypatch` without declaring the fixture parameter.                                                                                                                                  | Add `monkeypatch` as a parameter.                                                                                                                                                                                           |

### 3.3 `tests/unit/test_research_dashboard.py`

| Test                                  | Original objective                                                                                       | Failure                                                                                                                                       | Root cause                                                                                                                                                                                            | Fix strategy                                                                                                                                                                                                                |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_opportunities_endpoint_returns_persisted_snapshots` | The dashboard lists the best `is_actionable` snapshots.                                          | `TypeError: ResearchScore.__init__() got an unexpected keyword argument 'overall_score'`                                                      | The WIP rewrite renamed the field to `model_score`. Test still passes `overall_score=...` to the dataclass.                                                                                           | Update the `_seed_score` fixture to pass `model_score=score` (and other renamed fields).                                                                                                                                     |
| `test_opportunities_unknown_asset_kind_rejected` | `asset_kind=bonds` returns 400.                                                                          | Same root cause (test depends on `_seed_score` fixture above).                                                                               | Same.                                                                                                                                                                                                 | Same.                                                                                                                                                                                                                       |
| `test_fundamentals_returns_data_when_provider_stubbed` | `/api/research/fundamentals/AAPL` returns 200 with stubbed providers.                              | `ImportError: cannot import name '_model_id_for' from 'monitor.research.models.scoring'`                                                      | The dashboard server uses `_model_id_for` for opportunities routing but the WIP rewrite deleted it.                                                                                                  | Re-export `_model_id_for` from `monitor.research.models.scoring` (the dashboard imports it from there).                                                                                                                    |
| `test_snapshot_endpoint_finds_matching_symbol` | The dashboard surfaces the latest snapshot per symbol.                                                  | Same `overall_score` field issue in the `_seed_score` fixture.                                                                                | Same.                                                                                                                                                                                                 | Same.                                                                                                                                                                                                                       |
| `test_scan_endpoint_runs_synchronously` | POST `/api/research/scan` returns the per-kind `ScanReport`.                                              | `AttributeError: <module 'monitor.research' from '...'> does not have the attribute 'fetch_metrics_for_ticker'`                              | The test monkey-patches `monitor.research.fetch_metrics_for_ticker` and `monitor.research.fetch_ratio_snapshot`; the WIP rewrite dropped the public re-export of `fetch_metrics_for_ticker`.        | Re-export `fetch_metrics_for_ticker = fetch_all_metrics` as a backwards-compatible alias (test stubbing path).                                                                                                              |

## 4. Deleted test inventory

### 4.1 `tests/unit/test_research_scoring.py`

The WIP commit `f96165a` deleted this file because it called
`valuation_score_equity`, `quality_score_equity`, etc. with positional
arguments and asserted on `score.overall_score`. The rewritten scoring
module:

1. Renamed `overall_score` -> `model_score`.
2. Removed the `free_cash_flow_positive` boolean (replaced with the raw
   `free_cash_flow` float).
3. Uses mandatory-evidence gates, so a test that asserts
   `score.is_complete` needs to be re-mapped to `required_evidence_met`
   and `is_actionable`.
4. Added explicit `data_completeness` and `is_stale` semantics.

The test's *validation objectives* (sub-score monotonicity, missing
data lowers score, ETF/equity independence) remain valuable. The test
file is restored with the new API; no validation objective is
discarded.

## 5. Action plan (each step ends with an incremental commit)

1. Restore `tests/unit/test_research_scoring.py` against the new API.
2. Re-export `concept_for`, `metric_slug`, `fetch_concept` and
   `_model_id_for` from `monitor.research.providers.sec_edgar` /
   `monitor.research.models.scoring`.
3. Fix the `_RateLimiter` typo.
4. Re-export `fetch_metrics_for_ticker = fetch_all_metrics` from
   `monitor.research`.
5. Patch the test fixtures (`_seed_score`, `_val`) to use the new
   field names.
6. Add the `monkeypatch` fixture parameter where missing.
7. Add a small "phase 3b api compatibility" test that asserts every
   re-exported symbol actually resolves (so future refactors cannot
   silently break the public surface).
8. Implement the persistent research scheduler, daily/weekly report
   generator, configurable universes, dashboard opportunity section,
   insufficient-data section and acceptance tests.
9. Run the full suite on a clean checkout.
10. Produce the Phase 3B supervisor report.
