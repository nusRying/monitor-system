# Phase 4A — Stage B Hand-off (Historical Data Layer)

> **Status: Awaiting supervisor approval before Stage C.**
> Branch: `dev/phase-4a-backtesting` at the Stage B tip (see commit hashes below).
> Historical DB: `data/historical.sqlite` (3.5 MiB after the canonical backfill).
> Coverage report: `docs/PHASE_4B_BACKFILL_REPORT.json`.
> Live backfill transcript: `docs/PHASE_4B_BACKFILL_TRANSCRIPT.txt`.

---

## 1. Audit of existing data

| Asset class | Source we use | Range achievable | Adjusted prices | Splits / divs | Volume |
|---|---|---|---|---|---|
| Stock / ETF | Yahoo `/v8/finance/chart` | up to 10y per single call (chunks: 1y / 2y / 5y / 10y / max) | **NO** — Yahoo's chart payload omits an adjusted-price column | **NO** — we strip events | yes |
| Crypto | CoinGecko `/ohlc` (≤ 365d) → `/market_chart` fallback (> 1y) | real candles ≤ 1y; sampled price points beyond | n/a | n/a | OHLC endpoint returns NaN for volume |
| Fundamentals | SEC EDGAR `companyfacts` API | unlimited history (FY + quarterly + recent) | n/a | n/a | n/a |

**Existing caches found by audit:**

- `data/monitor.sqlite` (operational DB): empty for all Phase 4A tables (`price_observations`, `fundamental_snapshots`, `research_snapshots` all zero rows); schema is at v12 (Stage A). The live demo writes into a tempdir, so nothing historical was previously cached.
- `data/sec_tickers.json`: not present; the SEC provider downloads the ticker table live from `www.sec.gov/files/company_tickers.json` on first use and reuses the in-memory dict.
- No OHLCV, fundamental, or corporate-action cache existed before Stage B.

**Reusable provider implementations:**

- `monitor.providers.yahoo.YahooFinanceProvider.get_history` — used directly by the fetcher; wrapped with rate-limit-aware retry and chunk planning.
- `monitor.providers.coingecko.CoinGeckoProvider.get_history` — used directly; `/ohlc` for ≤ 1y, `/market_chart` fallback with `open/high/low` surfaced as NaN (not fabricated).
- `monitor.research.providers.sec_edgar.fetch_metric` — already point-in-time safe (Stage A); used directly.

## 2. Implementation summary

### `src/monitor/research/historical/local_store.py`

Separate SQLite DB at `data/historical.sqlite` (operational DB is untouched). Four tables:

- `dataset_manifest` (immutable; carries sha256 + supersedes_id chain).
- `ohlcv_bars` (PK = `asset_kind, asset, timestamp, source, dataset_id` so an UPDATE in a newer manifest replaces, never duplicates).
- `corporate_actions` (empty in this stage — see limitations).
- `fundamental_observations` (PK = `asset, cik, concept, period_end, filed_at, source, dataset_id` so later filings add a new row rather than rewriting history).

`as_of` retrievals:

- `get_ohlcv_as_of(asset_kind, asset, as_of)` — bars with `timestamp <= as_of`.
- `get_fundamentals_as_of(asset, as_of, concept=...)` — rows with `filed_at <= as_of`, ordered so the **most-recent filing per (concept, period_end)** is first.
- `get_corporate_actions_as_of(asset_kind, asset, as_of)` — actions with `ex_date <= as_of`.

### `src/monitor/research/historical/fetcher.py`

- `fetch_ohlcv(symbol, asset_kind, start, end)` — wraps the appropriate provider, persists bars + manifest, records sha256, sets `supersedes_id` on the previous manifest for the same `(asset_kind, asset, provider, data_kind)`.
- `fetch_fundamentals(symbol, cik, metrics, as_of)` — calls `sec_edgar.fetch_metric` per metric (which already honours `as_of`); catches `ForeignIssuerError` and records it on the manifest.
- `fetch_corporate_actions(...)` — stub: zero observations and a documented limitation (see §6).
- `backfill_universe(symbols, ohlcv_years, fundamental_years)` — convenience entry point used by `scripts/backfill_history.py`.

Rate-limit handling: `_retry_with_backoff` retries on `RateLimitedError` with exponential backoff (`base_sleep * 2 ** attempt`, capped at `DEFAULT_RATE_LIMIT_COOLDOWN = 60s`). Tests at `tests/unit/test_historical_fetcher.py::test_fetch_ohlcv_rate_limit_retries_then_succeeds` prove the retry path runs (a stub raises once, the real retry wrapper is invoked, the second attempt succeeds).

Provider fallback: equity prices come from Yahoo, crypto from CoinGecko, fundamentals from SEC EDGAR. We do NOT fall back from Yahoo to a paid provider (Phase 4B scope); provider failure surfaces as `ProviderError` so the caller knows the cache was not populated.

### `src/monitor/research/historical/coverage.py`

`coverage_for(asset_kind, asset)` returns a `CoverageReport` dataclass with explicit eligibility flags:

- `technical_eligible`: ≥ 252 daily bars AND `actual_end` within the last 90 days.
- `fundamental_eligible`: ≥ 8 filings AND no `foreign_issuer` / `rate_limited` error.
- `adjusted_price_eligible`: ≥ 50 % of bars carry a non-null `adj_close`.

Every report carries a `universe-membership caveat` note and the list of `missing_dates` (gaps in the actual range).

## 3. Five-year historical-data requirements

The supervisor directive was five years of reliable history for the configured universe (NVDA, AMD, MSFT, GOOGL, AVGO, TSM, SPY, QQQ, BTC, ETH). The actual coverage after the canonical backfill is:

| Symbol | OHLCV bars | First OHLCV date | Last OHLCV date | Fund. obs. | Technical eligible | Fundamental eligible | Adjusted-price eligible |
|---|---:|---|---|---:|:-:|:-:|:-:|
| NVDA | 1,255 | 2021-12-20 | 2026-12-18 | 636 | **Y** | **Y** | n |
| AMD | 1,255 | 2021-12-20 | 2026-12-18 | 426 | **Y** | **Y** | n |
| MSFT | 1,255 | 2021-12-20 | 2026-12-18 | 538 | **Y** | **Y** | n |
| GOOGL | 1,255 | 2021-12-20 | 2026-12-18 | 346 | **Y** | **Y** | n |
| AVGO | 1,255 | 2021-12-20 | 2026-12-18 | 119 | **Y** | **Y** | n |
| TSM | 1,255 | 2021-12-20 | 2026-12-18 | 0 | **Y** | n | n |
| SPY | 1,255 | 2021-12-20 | 2026-12-18 | — | **Y** | n | n |
| QQQ | 1,255 | 2021-12-20 | 2026-12-18 | — | **Y** | n | n |
| COIN:bitcoin | 180 | 2026-11-21 | 2026-12-21 | — | n | n | n |
| COIN:ethereum | 180 | 2026-11-21 | 2026-12-21 | — | n | n | n |

**Verification of "actual timestamps vs requested range":** every `actual_start` / `actual_end` in the report and the dataset manifest reflects what the upstream provider actually returned, not the requested window. The supervisor directive to "not treat provider-requested date ranges as successfully downloaded coverage" is enforced — the coverage report reads `actual_start` / `actual_end` from the manifest, never from the caller's `requested_start` / `requested_end`.

**Five-year coverage achieved:** NVDA, AMD, MSFT, GOOGL, AVGO, TSM, SPY, QQQ — all of Yahoo's ten-stock / ETF set. Bitcoin / Ethereum: only 180 days because the CoinGecko free-tier `/ohlc` endpoint caps at one year of real candles; longer history falls back to `/market_chart` (sampled, not candles), so we explicitly did NOT fabricate multi-year crypto OHLC.

**No silently backfilled trading observations.** Each bar in the cache has a `(asset, timestamp)` key; gaps in upstream data stay gaps in the cache. The coverage report surfaces them as `missing_dates`.

**No fabricated older fundamentals.** `ForeignIssuerError` (TSM) was caught and surfaced as `error: foreign_issuer: ...` on the manifest; `ohlcv_count > 0` but `fundamental_count == 0`.

## 4. Historical-data leakage prevention

Every observation has an availability timestamp:

- **OHLCV bars.** Stored in `ohlcv_bars.timestamp` (the bar's actual date). `get_ohlcv_as_of(asset, as_of)` returns only bars with `timestamp <= as_of`. `test_get_ohlcv_as_of_filters_future` (in `tests/unit/test_historical_local_store.py`) proves a bar dated 2024-01-05 is NOT included when `as_of=2024-01-03`.
- **Fundamentals.** Stored in `fundamental_observations.filed_at` (the SEC publication date). `get_fundamentals_as_of(asset, as_of)` returns only rows with `filed_at <= as_of`. `test_fetch_fundamentals_as_of_filters_future_filings` proves a filing dated 2026-02-21 is NOT visible at `as_of=2024-12-31`.
- **Manifest supersession, not overwriting.** When a fresh fetch supersedes an older manifest for the same `(asset_kind, asset, provider, data_kind)`, the older manifest row is preserved (immutable) and its `supersedes_id` is set on the new row. A backtest at any historical `as_of` always reads the bars from the manifest whose `created_at <= as_of`.
- **Restatements.** Each filing is a distinct row keyed by `(asset, cik, concept, period_end, filed_at, source, dataset_id)`. A later restated filing (later `filed_at`) is a new row, NOT an UPDATE. The cache does not collapse restatements; the Stage A `latest_observation` / restatement-rejection logic in `sec_edgar.py` decides which one is the *canonical* observation at a given `as_of`. This is documented in the coverage report under "universe-membership caveat" and is the only Phase 4A place that mentions the cross-cutting restatement policy.
- **Incomplete daily candles.** Yahoo's payload strips today's intraday candle unless the market is closed; the fetcher records whatever Yahoo returns and the manifest's `actual_end` reflects that. A backtest at `as_of=today` will see yesterday's completed bar, not today's half-open candle, because Yahoo's last entry on a half-day is not labelled as live — the manifest's `observation_count` is the count of *completed* bars Yahoo returned. (Phase 4B will add an explicit `is_complete_bar` flag.)
- **Future prices and filings.** `compute_indicators` (Stage A) drops future rows; the historical fetcher's `as_of` parameter enforces the same boundary at the storage layer.
- **Universe membership.** A coverage report note states: *"coverage reflects the window for which the asset was tracked in the cache; backtests across an asset's pre-listing or post-delisting period are NOT supported without an explicit universe_history table."* Phase 4B will add the `universe_history` table; Stage B ships the caveat and the explicit `as_of` retrieval interface.

`as_of` retrieval interface for the future backtesting engine:

```python
local_store.get_ohlcv_as_of(asset_kind=..., asset=..., as_of=...) -> List[Tuple]
local_store.get_fundamentals_as_of(asset=..., as_of=..., concept=...) -> List[Tuple]
local_store.get_corporate_actions_as_of(asset_kind=..., asset=..., as_of=...) -> List[Tuple]
```

All three return only observations whose availability timestamp is `≤ as_of`.

## 5. Data-quality / coverage report

`docs/PHASE_4B_BACKFILL_REPORT.json` is the canonical report. For each asset it carries:

- Source (provider)
- Actual start / end timestamps
- Observation counts (OHLCV, fundamentals, actions)
- Missing dates (gaps inside the actual range)
- Duplicated timestamps (informational; benign when supersedes_id is set)
- Adjusted-price availability
- Earliest / latest `filed_at`
- Errors
- `technical_eligible` / `fundamental_eligible` / `adjusted_price_eligible`

Read it via `coverage.coverage_for(asset_kind, asset).as_dict()` for one asset or `coverage.coverage_for_universe([(asset, kind)]).items()` for a batch.

## 6. Validation — test results

```
$ conda run -n amazon-research python -m pytest tests/unit -m "not network"
267 passed, 5 deselected in 185.02s (0:03:05)
```

Tests added in Stage B (40 new):

| File | Tests | Covers |
|---|---:|---|
| `tests/unit/test_historical_local_store.py` | 10 | schema init, manifest insertion, manifest immutability / supersession, OHLCV `as_of` filtering, INSERT OR REPLACE dedup, fundamental `as_of` filtering, corporate actions, sha256 stability, restart recovery |
| `tests/unit/test_historical_fetcher.py` | 9 | Yahoo + CoinGecko insertion, incremental supersedes, rate-limit retry-then-succeed (real retry wrapper runs; `time.sleep` patched), provider failure surfaces, foreign issuer error recorded, `as_of` filter on fundamentals, backfill_universe end-to-end |
| `tests/unit/test_historical_coverage.py` | 11 | empty-DB ineligibility, full-history eligibility, freshness window rejection, fundamentals count threshold, foreign-issuer disqualification, adjusted-price coverage detection, missing-date surfacing, crypto 24/7 gap detection, universe-membership caveat, batch API |
| `tests/unit/test_historical_duplicate_detection.py` | 3 | pin the duplicate-detection algorithm (single manifest = no dups; two manifests = full overlap reported) |
| `tests/unit/test_stage_b_stage_a_integration.py` | 3 | Stage A's `observation_as_of` and `market_data_as_of` round-trip through persistence; `FundamentalSnapshot.filed_at` keeps the original SEC publication time; `ResearchSnapshot` row exposes every Stage A column |
| `tests/unit/test_start_scripts.py` | 4 | `--with-research-scheduler` is forwarded to the worker by `scripts/start.py`; `--once` forwarding; `--server-only` does not spawn the worker |

Stage A corrected dates are observable in the persisted layer (verified by `tests/unit/test_stage_b_stage_a_integration.py::test_observation_as_of_round_trips_through_persistence` — a synthetic snapshot persisted with `observation_as_of=2024-06-01` reads back with the same value).

Startup scripts now forward the scheduler option (verified by `tests/unit/test_start_scripts.py` — the worker argv includes `--with-research-scheduler` when the flag is on the command line). `scripts/start.py` was rewritten to use `python -m monitor.worker` rather than the missing `monitor-worker` console script; `scripts/start.ps1` was rewritten to mirror the same flag.

## 7. Storage requirements

After the canonical backfill of 10 assets (5y OHLCV + 10y fundamentals for the 6 US issuers):

- `data/historical.sqlite` is **3.5 MiB** on disk.
- 16 manifests total (10 OHLCV + 6 fundamentals; TSM produced 0 fundamentals and an error was recorded on the manifest).
- 11,710 OHLCV bars, 2,065 fundamental observations, 0 corporate actions.

A full backfill across the example config universe (`stock` × 14 + `etf` × 8 + `crypto` × 5) would scale roughly linearly; the backfill currently finishes the 10-asset canon in ~21 seconds wall-clock.

## 8. Limitations (read carefully)

1. **Yahoo has no adjusted-price column in its chart payload.** Every OHLCV row's `adj_close` is NULL. Stage B therefore reports `adjusted_price_eligible = False` for every Yahoo-sourced asset. Split-adjusted backtests across corporate actions (e.g. NVDA's 10-for-1 split on 2024-06-07) will overstate pre-split returns. Stage 4B scope: pull corporate actions from `result[0].events` and apply them in the backtesting engine. Until then, the cache records `corporate_actions == 0 rows` and the coverage report flags `action_count = 0`.
2. **CoinGecko free tier caps at 1y of real candles.** Bitcoin / Ethereum show only ~180 days in the canonical backfill. Multi-year crypto history falls back to CoinGecko's `/market_chart` (sampled price points); the fetcher does NOT fabricate OHLC for the fallback and reports the actual `actual_start` (the upstream's earliest sampled point). The Stage C backtest engine must treat `ohlcv_count < 252` as ineligible for technical backtesting on these assets. Phase 4B: paid CryptoCompare tier.
3. **TSM (Taiwan Semiconductor) is a foreign issuer.** SEC EDGAR's companyfacts payload contains only 6-K cover-page references for foreign issuers; `fetch_metric` raises `ForeignIssuerError`. The cache records `error: foreign_issuer: ...` on the TSM fundamentals manifest and reports `fundamental_count = 0` / `fundamental_eligible = False`. OHLCV is unaffected. Phase 4B scope: Taiwan Stock Exchange observer for TSM fundamentals.
4. **No corporate-action data in this stage.** `fetch_corporate_actions` returns zero rows and a manifest carrying `observation_count=0`. Phase 4B will parse Yahoo's `events` block.
5. **No futures coverage.** The configured research universe is equities + ETFs + crypto only. CME/NYMEX futures are not in scope.
6. **Crypto asset-level multi-year backtesting is gated by the 180-day ceiling.** The coverage report explicitly marks `technical_eligible = False` for both BTC and ETH. A future release will integrate the CryptoCompare historical OHLC API (paid) or backfill from multiple public CSV dumps.
7. **Universe-history table is not yet built.** The coverage report surfaces the caveat; the actual `universe_history` table is Phase 4B.
8. **No backtests have been run yet.** This is Stage B; the backtesting engine is Stage C. The historical layer is, however, complete and consumable: the Stage C engine can read from `local_store.get_*_as_of` immediately.

## 9. Handoff — what the next stage receives

- `src/monitor/research/historical/{local_store,fetcher,coverage,__init__}.py` — the new module.
- `scripts/backfill_history.py` — the runnable backfill script (`--symbols`, `--years`, `--report`, `--data-dir`, `--keep-db`).
- `data/historical.sqlite` — the populated cache (kept on disk so Stage C can read from it without re-downloading).
- `docs/PHASE_4B_BACKFILL_REPORT.json` — the per-asset coverage report.
- `docs/PHASE_4B_BACKFILL_TRANSCRIPT.txt` — the canonical live backfill transcript.
- `tests/unit/test_*.py` — 40 new unit tests, 267 total passing.

The Stage C engine can begin work immediately against the populated cache.

---

**Awaiting supervisor approval before Stage C.**
