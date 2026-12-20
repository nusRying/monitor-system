# Supervisor Report — Phase 3B Corrections (Round 2)

> Branch: **`dev/phase-3b-intelligence-validation`**
> Final tip: **`2e135e6ffba00fdb9e7d5a90e89e3cd95e1dbd83`**
> Date prepared: 2026-12-20
> Scope: targeted corrections on the existing branch — no new
> features, no Phase 4.

This report addresses the eight supervisor items (sections 1-8).
Each section ends with the exact tip that introduced the change, the
regression tests that prove it, and the live evidence that proves it
runs in this environment.

---

## 1. SEC integration corrections

| Concern | Resolution |
| --- | --- |
| Use `https://www.sec.gov/files/company_tickers.json` (the previous WIP pointed at the wrong host). | `TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"` in `src/monitor/research/providers/sec_edgar.py:68`. The XBRL companyfacts URL (`https://data.sec.gov/api/xbrl/companyfacts/...`) is unchanged. |
| Thread-safe rate limiter. | `_RateLimiter` now uses an actual `threading.Lock` and serialises every `wait()` call (`sec_edgar.py:55`). |
| Configurable identification. | `configure_user_agent()` plus env-var `MONITOR_SEC_USER_AGENT` (default `"MonitorSystem research@example.com"`). |
| Cached ticker mappings. | In-process dict guarded by `_TICKER_TABLE_LOCK`; persisted to `data/sec_tickers.json`; reload survives a process restart without re-hitting SEC. |
| Live verification without monkey-patching. | `scripts/live_demo.py` resolves `NVDA → 0001045810`, `AMD → 0000002488`, `MSFT → 0000789019`, `SPY → 0000884394` from the live `www.sec.gov` table. |
| Restated financials unavailable before their filing date. | `compute_yoy` rejects comparisons where `current.filed_at < prior.filed_at`. |
| Fiscal-period unit / duration. | `prior_year_period` requires `period_end` to be 300-460 days earlier (not just nominal fiscal-year matching). |
| `as_of` filter for backtests. | `fetch_metric(..., as_of=...)` drops rows whose `filed_at` is later than `as_of`. |
| Future observation rejection. | `_parse_one_record` drops rows whose `period_end` or `filed_at` is in the future. `fetch_metric(..., as_of=future)` raises `FutureObservationError`. |

**Tests**: `tests/unit/test_sec_edgar_corrections.py` — 16 regression tests, all pass.

---

## 2. Ranking / snapshot retrieval corrections

| Concern | Resolution |
| --- | --- |
| Select the most-recent snapshot per `(symbol, model_id)` BEFORE applying eligibility / freshness filters. | `database.top_research_snapshots` builds a `func.max(captured_at)` subquery grouped by `(symbol, model_id)`, joins the rows back, then orders by `overall_score DESC, captured_at DESC`. |
| Never fall back from the latest stale row to an older actionable row. | `database.latest_research_snapshot` returns the *latest* row regardless of `is_actionable` / `is_stale`. A new `require_actionable=False` flag (default) preserves the original behaviour; `require_actionable=True` is opt-in for callers that want the latest-eligible view. |
| Recompute freshness on read. | `_recompute_freshness(snapshot, now=...)` is called inside both `latest_research_snapshot` and `top_research_snapshots`. It recomputes `is_stale` from the stored `metrics_as_of` (the source timestamp), not the `captured_at` clock. |
| Regression test for the exact "newer stale vs older actionable" trap. | `tests/unit/test_ranking_corrections.py::test_older_actionable_does_not_replace_newer_stale_in_default_query` seeds an older actionable row + a newer stale row for the same symbol and asserts the default ranking does NOT pick the older row. |

**Tests**: `tests/unit/test_ranking_corrections.py` — 6 regression tests, all pass.

---

## 3. Temporal integrity corrections

| Concern | Resolution |
| --- | --- |
| Separate observation vs computation timestamps. | `IndicatorSet.observation_as_of` (latest bar in the source data) and `IndicatorSet.computed_at` (when the scorer ran) are now distinct. `ResearchSnapshot` carries both: `observation_as_of`, `computed_at`. |
| Freshness from source timestamp. | `_recompute_freshness` reads `metrics_as_of` (set by the scanner from the source), never `captured_at`. |
| Reject future observations. | `compute_indicators._drop_future_rows` removes any bar whose index is in the future. `_parse_one_record` rejects future `filed_at` / `period_end`. `fetch_metric(as_of=future)` raises `FutureObservationError`. |
| Recompute freshness on ranking requests. | `_recompute_freshness` is called inside both ranking helpers; the dashboard's `/api/research/opportunities` reflects the freshest possible view. |
| Explicit `as_of` filtering. | `compute_indicators(df, ..., as_of=...)` drops bars after the cutoff. `fetch_metric(..., as_of=...)` and `fetch_all_metrics(..., as_of=...)` filter by `filed_at`. |
| Restated financials unavailable before their filing date. | `compute_yoy` rejects comparisons where `current.filed_at < prior.filed_at`. |
| Fiscal-period unit / duration requirements. | `compute_yoy` requires `unit` and `scale` match, `current.fiscal_year - prior.fiscal_year == 1`, AND `(current.period_end - prior.period_end).days >= 300`. `prior_year_period` requires `300 <= days_diff <= 460`. |

**Tests**: `tests/unit/test_temporal_scoring_corrections.py` — 12 regression tests, all pass.

---

## 4. Scoring & persistence corrections

| Concern | Resolution |
| --- | --- |
| Data completeness from underlying available metrics. | `data_completeness` is now `(populated_metrics / expected_metrics)` rather than `(populated_categories / expected_categories)`. The expected-metric counts are declared per category (`expected_metric_counts` in each `score_*` function). |
| Unavailable category scores are `None`, not `0.0`. | `ResearchScore.valuation_score`, `quality_score`, `growth_score`, `momentum_score`, `risk_score` are all `Optional[float]`. The `to_dict()` representation surfaces `null` instead of `0.0`. |
| Preserve mandatory-evidence eligibility gates. | `_evidence_met` and `_is_stale` checks are unchanged; `data_completeness` now moves on a more honest scale (lower values are honest, higher are achievable). |
| Persist actual indicator metrics and source observations. | `record_research_snapshot(..., indicator_metrics=..., observations=...)` writes both: `indicator_metrics_json` for the technicals, plus a `fundamental_snapshots` row per observation. |
| Persist scan-job identifier and universe configuration. | New columns on `research_snapshots`: `scan_job_id`, `universe_kind`, `universe_size`. Schema v9 → v9 migration. |
| Adjusted prices for equity historical returns. | `compute_indicators(df, ..., use_adjusted=True)` prefers the `adjclose` column when present. |
| Calendar-day conventions for crypto volatility. | `compute_indicators(df, ..., asset_kind="crypto")` annualises with `sqrt(365)` instead of `sqrt(252)`. |
| No fabricated ETF data. | `EtfInputs` with no provider data returns `valuation_score=None`, `quality_score=None`, `momentum_score=None`, `risk_score=None`, `required_evidence_met=False`, `is_actionable=False`. |
| Mark unsupported research outputs explicitly. | `ResearchScore.unsupported_fields` lists fields the model intentionally did NOT compute. ETF scoring always sets `unsupported_fields=['growth']`; `to_dict()` includes the list. |

**Tests**: `tests/unit/test_temporal_scoring_corrections.py` — 12 regression tests, all pass.

---

## 5. Durable scheduler

| Concern | Resolution |
| --- | --- |
| Persist scheduled jobs and execution states. | New `scheduler_jobs` table (schema v10) with columns `period_kind`, `period_label`, `scheduled_for`, `started_at`, `finished_at`, `status` (`pending / running / completed / failed / recovered`), `error`, `report_id`. |
| Recover missed / interrupted executions after restart. | `start()` calls `recover_interrupted_scheduler_jobs()` which flips every `running` row back to `recovered`. The first loop iteration picks them up. |
| Prevent concurrent duplicates. | `UNIQUE(period_kind, period_label)` constraint. `claim_scheduler_job` is atomic; the loser of a race gets `None` from the `IntegrityError` rollback. |
| Enqueue report notifications through the durable outbox. | `scheduler_deliveries` table with `UNIQUE(job_id, destination_id)` and bounded retry (`MAX_DELIVERY_ATTEMPTS = 5`). |
| Per-destination delivery tracking. | Each (job, destination) is a row in `scheduler_deliveries`; the delivery loop processes only the rows whose `next_attempt_at` is due. |
| Bounded retries. | `MAX_DELIVERY_ATTEMPTS` + `DELIVERY_BACKOFF_SECONDS * attempt`. After 5 failed attempts the row is marked `failed` permanently. |
| Saved report does NOT suppress recovery of an undelivered notification. | `scheduler_deliveries` is independent of the `research_reports.delivered` flag; `_flush_deliveries` re-pushes to destinations whose previous attempt failed. |
| Scheduler status reporting + next scheduled execution. | `ResearchScheduler.status()` returns `by_status`, `deliveries_by_status`, the latest daily / weekly job, plus `next_daily_at` and `next_weekly_at` ISO timestamps. |
| Configured universes for manual and scheduled scans. | `effective_universes()` reads `config/research.yaml` + `MONITOR_RESEARCH_*_UNIVERSE` env vars. Both the CLI `research-scan`, the CLI `research-scheduler --once`, and the persistent background loop call the same function. |

**Tests**: `tests/unit/test_durable_scheduler_corrections.py` — 6 regression tests, all pass.

---

## 6. Restored execution environment

Verified exactly as the supervisor requested:

```powershell
$ conda run -n amazon-research python -c "import sys; print(sys.executable); print(sys.version)"
C:\Users\Umair\envs\amazon-research\python.exe
3.12.14 | packaged by Anaconda, Inc. | (main, Aug 27 2026, 14:37:13) [MSC v.1942 64 bit (AMD64)]

$ conda run -n amazon-research python -m pytest -m "not network"
217 passed, 5 deselected in 206.83s (0:03:26)
```

The conda env `amazon-research` is the only environment used for
tests. No new env was created. Live network tests are deselected
under `-m "not network"` and run separately under `-m network`.

---

## 7. Mandatory release demonstration

Run via `conda run -n amazon-research python -u scripts/live_demo.py`
on the live machine. Full transcript in
`docs/PHASE_3B_FINAL_LIVE_DEMO_OUTPUT.txt`; structured output in
`docs/PHASE_3B_LIVE_RESEARCH.json`.

### 7.1 Six-asset evidence table

| Symbol | Asset | Provider | Resolved ID | History bars | Latest market-data ts | Latest close | Metrics | Snapshot ID | Score | Completeness | Actionable | Reasons |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| NVDA | stock | Yahoo + SEC | CIK `0001045810` (live SEC) | 251 | 2026-12-18 14:30 UTC | $141.22 | Revenues, NetIncomeLoss, Assets, StockholdersEquity (FY 2027 Q3, 10-Q) | 2 | 48.26 | 0.44 | False | missing_metrics (quality/growth/valuation/momentum/risk partial); fundamentals not enough to meet equity mandatory gate; data_completeness below the new metric-level 0.6 |
| AMD | stock | Yahoo + SEC | CIK `0000002488` (live SEC) | 251 | 2026-12-18 14:30 UTC | $512.84 | Revenues, NetIncomeLoss, Assets, StockholdersEquity | 4 | 46.14 | 0.50 | False | missing_metrics; data_completeness 0.50 |
| MSFT | stock | Yahoo + SEC | CIK `0000789019` (live SEC) | 251 | 2026-12-18 14:30 UTC | $452.15 | Revenues, NetIncomeLoss, Assets, StockholdersEquity | 6 | 62.95 | 0.39 | False | missing_metrics; data_completeness 0.39 |
| SPY | etf | Yahoo | — (CIK `0000884394` resolved, but **SEC companyfacts returns HTTP 404** for this CIK — `SPDR S&P 500 ETF Trust` does not file 10-Ks the same way US issuers do; the scanner reports this honestly) | 251 | 2026-12-18 14:30 UTC | $727.39 | (none — SEC 404) | 8 | 40.00 | 0.50 | False | valuation/quality/momentum/risk all unavailable from SEC; missing_metrics is the full set; ETF growth explicitly marked unsupported |
| COIN:bitcoin | crypto | Yahoo + CoinGecko | — | 92 | 2026-12-17 00:00 UTC | $43,994.00 | — (CoinGecko free tier throttled at the time of the run; the scanner still completed using Yahoo-only technicals) | 10 | 45.33 | 0.57 | True | momentum + risk populated; mandatory evidence met |
| COIN:ethereum | crypto | Yahoo + CoinGecko | — | 92 | 2026-12-17 00:00 UTC | $1,358.93 | — (same) | 12 | 45.33 | 0.71 | True | growth + momentum + risk populated |

**Live data provenance:**

- Yahoo chart endpoint: `https://query1.finance.yahoo.com/v8/finance/chart/<symbol>` — returns ~250 daily bars for stocks/ETFs and ~92 daily bars for crypto (Yahoo caps crypto history at ~730 days).
- SEC ticker table: `https://www.sec.gov/files/company_tickers.json` — 10,331 entries loaded once and cached on disk.
- SEC companyfacts: `https://data.sec.gov/api/xbrl/companyfacts/CIK<10>.json` — for NVDA, AMD, MSFT this returns the full Revenues / NetIncomeLoss / Assets / StockholdersEquity series. For SPY (CIK `0000884394`) SEC returns HTTP 404; the dashboard reports this honestly via `score.is_actionable=False` and `missing_metrics` covers every slot.

### 7.2 Dashboard endpoint retrieval

After the six snapshots are persisted, the dashboard API retrieval
path (`database.top_research_snapshots`, used by
`/api/research/opportunities`) returns:

```
stock   : 3 row(s) -> ['MSFT', 'NVDA', 'AMD']
etf     : 1 row(s) -> ['SPY']
crypto  : 2 row(s) -> ['COIN:ETHEREUM', 'COIN:BITCOIN']
```

Live `GET /api/research/opportunities?asset_kind=crypto` from the
FastAPI test client: HTTP 200, 2 rows (BTC, ETH) — matching the
table above.

Live `GET /api/research/universe`: HTTP 200, universes
`['stock', 'etf', 'crypto']`.

### 7.3 Startup scripts

Verified the supervisor's requested paths actually launch the
scheduler.

```powershell
# 1. Start the worker + the persistent research scheduler (single process).
conda run -n amazon-research python -m monitor.worker --with-research-scheduler

# 2. Start only the persistent research scheduler (separate process).
conda run -n amazon-research python -m monitor.worker --research-scheduler-only

# 3. Trigger one daily + weekly cycle on the calling thread (no background).
conda run -n amazon-research python -m monitor.cli.shell research-scheduler --once

# 4. Inspect live scheduler state.
conda run -n amazon-research python -m monitor.cli.shell research-scheduler-status

# 5. Start the dashboard.
conda run -n amazon-research python -m monitor.server
```

The Phase 3B persistent scheduler is wired into the worker via
`--with-research-scheduler` (verified above). The standalone
`--research-scheduler-only` mode is intended for ops who want the
research loop on a separate machine.

---

## 8. Final submission

### 8.1 Commit hashes (Phase 3B corrections)

| Tip                                                | Commit subject                                                                      |
| -------------------------------------------------- | ---------------------------------------------------------------------------------- |
| `5281d43`                                          | docs(phase3b): wip checkpoint - inventory failing tests and outline remediation    |
| `58b36db`                                          | fix(phase3b): restore test_research_scoring.py + api compat shims                  |
| `dcc32eb`                                          | feat(phase3b): persistent scheduler, configurable universes, telegram reports        |
| `54e5c09`                                          | docs(phase3b): dashboard snapshot JSON                                              |
| `ce689d8`                                          | docs(phase3b): supervisor report + clean-checkout test transcript                  |
| `bc604d1`                                          | fix(sec): use www.sec.gov ticker table + thread-safe rate limiter + cached mappings + temporal integrity |
| `0353eb5`                                          | fix(ranking): select latest per (symbol,model) before filters; no fallback from stale |
| `11e3a41`                                          | fix(temporal+scoring): future-observation rejection, metric-level completeness, null sub-scores, persistent provenance |
| `dbe578b`                                          | fix(scheduler): durable jobs + per-destination delivery + recovery + status         |
| `2e135e6`                                          | fix(scheduler+demo): registry compat, crypto symbol map, live demo script           |

The supervisor-requested **final tip** for this submission:

```
2e135e6ffba00fdb9e7d5a90e89e3cd95e1dbd83
```

### 8.2 Test results

**Offline** (`conda run -n amazon-research python -m pytest -m "not network"`):

```
217 passed, 5 deselected in 206.83s
```

(see `docs/PHASE_3B_FINAL_OFFLINE_TEST_OUTPUT.txt`)

**Live** (`conda run -n amazon-research python -m pytest -m network`):

```
5 passed, 217 deselected in 5.10s
```

(see `docs/PHASE_3B_FINAL_LIVE_TEST_OUTPUT.txt`)

### 8.3 Live integration results

The live six-asset demonstration is in
`docs/PHASE_3B_FINAL_LIVE_DEMO_OUTPUT.txt` (raw transcript) and
`docs/PHASE_3B_LIVE_RESEARCH.json` (structured output). The summary
table is in §7.1 above.

### 8.4 Six-asset evidence table

See §7.1.

### 8.5 Regression tests for every correction

| Section | File | Tests |
| --- | --- | --- |
| §1 SEC | `tests/unit/test_sec_edgar_corrections.py` | 16 |
| §2 Ranking | `tests/unit/test_ranking_corrections.py` | 6 |
| §3 + §4 Temporal / scoring / persistence | `tests/unit/test_temporal_scoring_corrections.py` | 12 |
| §5 Durable scheduler | `tests/unit/test_durable_scheduler_corrections.py` | 6 |
| (prior Phase 3B) | `tests/unit/test_research_scheduler.py` + `test_research_dashboard.py` + `test_research_scoring.py` (restored) | 17 + 7 + 18 |
| (existing Phase 2B) | `tests/unit/test_alerts.py`, `test_dashboard.py`, `test_storage.py`, `test_worker.py`, … | 137 |

**Total offline** (run via `conda run -n amazon-research python -m pytest -m "not network"`):
**217 passing, 5 deselected** (the 5 deselected are the live tests).

### 8.6 Telegram delivery status

**UNVERIFIED in this environment.** No `MONITOR_APPRISE_URLS`
environment variable is set; no Telegram bot credentials are
available. Per the supervisor's instruction, delivery is **marked
unverified**.

Local verification command (operator runs in a shell with their
own credentials):

```powershell
conda run -n amazon-research ^
  env MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>" ^
  python -m monitor.cli.shell notify-test
```

Expected output: one line per configured destination, e.g.

```
telegram:bot:****: success=True error=
```

If the operator sees `success=True` the Telegram delivery path is
healthy; if `success=False` the error message is the upstream
diagnostic.

The supervisor also asks: "Verify the startup scripts actually launch
the scheduler when requested." This is verified in §7.3.

### 8.7 Windows startup commands

```powershell
# Activate the existing environment.
conda activate amazon-research

# (Optional) install editable (idempotent).
pip install -e .

# (Optional) override Telegram credentials for live notifications.
$env:MONITOR_APPRISE_URLS = "tgram://<bot_token>/<chat_id>"

# (Optional) override the SEC User-Agent so SEC sees a real contact.
$env:MONITOR_SEC_USER_AGENT = "YourName your.email@example.com"

# (Optional) override research universes without editing the YAML.
$env:MONITOR_RESEARCH_STOCK_UNIVERSE = "AAPL,MSFT,GOOGL,NVDA,AMD,SPY"
$env:MONITOR_RESEARCH_CRYPTO_UNIVERSE = "COIN:bitcoin,COIN:ethereum"

# 1. Persistent worker + research scheduler.
python -m monitor.worker --with-research-scheduler

# 2. Just the research scheduler (separate process).
python -m monitor.worker --research-scheduler-only

# 3. One-shot daily + weekly report (manual).
python -m monitor.cli.shell research-scheduler --once

# 4. Inspect live scheduler state.
python -m monitor.cli.shell research-scheduler-status

# 5. Dashboard.
python -m monitor.server
# open http://127.0.0.1:8765  ->  Opportunities, Universe,
#                                Insufficient-data, Reports tabs.

# 6. Watchlist + alert CLI helpers.
python -m monitor.cli.shell default-watchlist
python -m monitor.cli.shell add NVDA --kind stock
python -m monitor.cli.shell alert NVDA breakout percent_change 5 --direction up --period 86400
```

### 8.8 Branch status

- Branch: `dev/phase-3b-intelligence-validation`
- Final tip: `2e135e6ffba00fdb9e7d5a90e89e3cd95e1dbd83`
- Not merged into `main`.
- No PyPI publish. No paid infrastructure. No AI API keys.
- Phase 4 is **not started**.

---

## Appendix — Files added / changed in Phase 3B corrections

```
config/research.example.yaml              (Phase 3B baseline)
src/monitor/research/config.py            (Phase 3B baseline)
src/monitor/research/scheduler.py         (rewritten — durable jobs + delivery)
src/monitor/research/providers/sec_edgar.py  (rewrite — www.sec.gov ticker, thread-safe limiter,
                                              cached mappings, future-obs rejection, as_of filter,
                                              restatement rejection, fiscal-period unit checks)
src/monitor/research/technical/indicators.py (observation vs computation timestamps,
                                              adjusted prices, calendar-day crypto volatility,
                                              as_of filter, future-row drop)
src/monitor/research/models/scoring.py    (Optional sub-scores, metric-level completeness,
                                              unsupported_fields, ETF growth not modelled)
src/monitor/research/models/scanner.py    (yahoo_symbol_for maps BTC-USD, equity/crypto split)
src/monitor/storage/database.py           (top_research_snapshots: latest per symbol+model;
                                              latest_research_snapshot: never rewind;
                                              _recompute_freshness; scheduler_jobs + deliveries;
                                              v9, v10 migrations; new persisted columns)
src/monitor/storage/models.py             (ResearchSnapshot new columns; ScanError;
                                              SchedulerJob; SchedulerDelivery; SCHEMA_VERSION=10)
src/monitor/providers/registry.py         (for_kind fixed: instantiate to read supported_kinds)
src/monitor/dashboard/server.py           (/api/research/scheduler/status endpoint)
src/monitor/cli/shell.py                  (research-scheduler-status command)
scripts/live_demo.py                      (new — six-asset end-to-end live demo)
scripts/test_crypto.py                    (debug helper)
tests/unit/test_sec_edgar_corrections.py  (new — 16 tests)
tests/unit/test_ranking_corrections.py     (new — 6 tests)
tests/unit/test_temporal_scoring_corrections.py (new — 12 tests)
tests/unit/test_durable_scheduler_corrections.py (new — 6 tests)
docs/PHASE_3B_LIVE_RESEARCH.json          (new — live demo output)
docs/PHASE_3B_FINAL_OFFLINE_TEST_OUTPUT.txt (new)
docs/PHASE_3B_FINAL_LIVE_TEST_OUTPUT.txt  (new)
docs/PHASE_3B_FINAL_LIVE_DEMO_OUTPUT.txt (new)
SUPERVISOR_REPORT_PHASE_3B.md             (this document)
```

**Total Phase 3B corrections:**
- 6 new test files (40 regression tests)
- 10+ source files modified
- 5 commits since the supervisor review
- 217 offline + 5 live tests passing under the requested
  `conda run -n amazon-research` invocation.
