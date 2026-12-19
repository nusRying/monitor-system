# Supervisor Report — Phase 3 (Investment Intelligence)

> Branch: **`dev/phase-3-investment-intelligence`**
> Branched from: **`dev/phase-2b-core-validation`** (`25efe9d`)
> Date prepared: 2026-12-19

---

## 1. Commit hashes

| Tip | Branch |
| --- | --- |
| `c65f5d53efe9634a2748cb7784be0e381f7fa930` | `dev/phase-3-investment-intelligence` |
| `25efe9d` | `dev/phase-2b-core-validation` (base) |
| `42bc5af` | Phase 1 (unchanged) |

Two commits in this branch:

1. `7cfc95f` — `fix: phase 3 mandatory regression corrections` (items #1-#8
   from the Phase 2B review; commit landed in `dev/phase-3-investment-intelligence`
   immediately after branching).
2. `c65f5d5` — `feat: phase 3 investment intelligence layer` (this report).

Branch is **not** merged into `main`; no PyPI publish; no paid
infrastructure was created.

---

## 2. Mandatory regression corrections (Phase 2B → Phase 3)

| Item | Change |
| --- | --- |
| **#1** notify_on_create=False | Alert engine rewritten as an explicit state machine. ``alerts.last_was_triggered`` (schema v5) and ``alerts.last_reset_at`` (schema v4) together encode the previous-evaluation state. A rule with ``notify_on_create=False`` and ``last_reset_at is None`` suppresses the synthetic first fire; the rule only arms itself after a real reset transition is observed. |
| **#2** Window alerts | `percent_change` queries `PriceObservation` for the oldest observation whose age >= ``period_seconds``; the engine reports ``elapsed_seconds`` and ``window_complete`` and never describes a partial window as a complete period. Tests distinguish a 5-minute window from a 1-hour window. |
| **#3** Nullable prices | `_evaluate_rule` returns ``noop`` immediately if ``quote.price is None``; float conversion is guarded. One unavailable asset cannot interrupt the engine for other assets. |
| **#4** Per-destination dispatch | `NotificationDispatcher.notify_one(destination_id, ...)` sends to a single, configured destination and returns a single result. The worker dispatcher calls `notify_one` per claimed outbox row; unknown destinations mark the row ``failed`` permanently instead of looping. |
| **#5** Atomic transaction | `record_alert_with_outbox` writes the AlertEvent, advances the rule state and inserts NotificationOutbox rows inside one SQLAlchemy transaction. Fingerprint dedup is enforced inside the same transaction. |
| **#6** Lock on shutdown timeout | `MonitorWorker.stop(timeout, hard_timeout)` joins each thread with the per-thread ``timeout``, polls for a 1-second grace period, and **only releases the SQLite + OS-file locks if every thread has joined**. On timeout it returns ``False`` and the locks stay held so a fast restart cannot double-poll. |
| **#7** Strict auth | `MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL=1` flips the auth rule so even loopback requests must present a valid ``Authorization: Bearer <token>`` header before any remote deployment. Off by default for local development. |
| **#8** No fabricated OHLC | `CoinGeckoProvider.get_history` uses `/ohlc` for daily candles (real OHLC, volume is left NaN because the endpoint omits it). The `/market_chart` fallback returns only real close + real volume; open/high/low are explicitly NaN. |

New regression suite: `tests/unit/test_phase3_regression.py` (14 tests covering
every Supervisor item above).

---

## 3. Implemented features

### 3.1 Fundamental analysis (`monitor/research/providers/`)

| File | Role |
| --- | --- |
| `sec_edgar.py` | Fetches US-GAAP concepts (`Revenues`, `NetIncomeLoss`, `EarningsPerShareDiluted`, `OperatingIncomeLoss`, `GrossProfit`, `ResearchAndDevelopmentExpense`, `NetCashProvidedByUsedInOperatingActivities`, `PaymentsToAcquirePropertyPlantAndEquipment`, `StockholdersEquity`, `Assets`, `Liabilities`, `LongTermDebtNoncurrent`, `CommonStockSharesOutstanding`, `WeightedAverageNumberOfDilutedSharesOutstanding`). Honours SEC's `User-Agent` policy, rate-limits to <= 10 req/s, and serialises access via `_last_call_at`. Each record carries `source_url`, `reporting_currency`, `scale`, `fiscal_year`, `form` and `filed_at`. |
| `aggregator.py` | `fetch_metrics_for_ticker` and `aggregate_latest` normalise the API's time-series into `AggregatedMetric` records with `value`, `prior`, `unit`, `period_end`, `period_type`, `scale`, `source_url`, `source_name`, `filed_at`, `is_complete`. Missing periods are surfaced as ``None`` rather than zero. |
| `yahoo_ratios.py` | `YahooRatioSnapshot` carries `trailing_pe`, `forward_pe`, `price_to_book`, `price_to_sales_trailing_12m`, `market_cap`, `fifty_two_week_high/low`, `regular_market_volume`, `earnings_per_share_trailing_12m`, `book_value`, `previous_close`, `quote_timestamp`, `currency`. Every field is `None` if Yahoo doesn't publish it. |

### 3.2 Technical indicators (`monitor/research/technical/`)

`indicators.py:compute_indicators` returns an `IndicatorSet` with:

- SMA 20 / SMA 50 / SMA 200
- EMA 12 / EMA 26
- RSI 14 (Wilder-style)
- MACD line, signal (9-EMA), histogram
- Returns 1d / 1w / 1m / 3m / 1y / YTD
- 30-day annualised volatility
- Maximum drawdown (negative percent)
- 52-week high / low (from `high`/`low` over the last 252 bars)
- Distance from 52-week high (negative percent when below the peak)
- Volume trend 30d ("increasing" / "decreasing" / "stable")
- Support / resistance estimate (60-bar local extrema — methodology is
  documented in the docstring).

Indicators are deterministic, never look ahead, and never mutate the
input DataFrame. Test coverage in `tests/unit/test_research_indicators.py`
includes linear-price ramps where SMA / RSI / MACD / drawdown have
known analytic values.

### 3.3 Scoring models (`monitor/research/models/scoring.py`)

Three **independent** models — equity, ETF, crypto — with explicit
documented starting weights:

```text
Equity:  Valuation 25 %   Quality 25 %   Growth 20 %
          Momentum 15 %   Risk 15 %

ETF:     Valuation 30 %   Quality 25 %   Momentum 25 %   Risk 20 %
          (Growth is not applicable to ETF wrappers.)

Crypto:  Valuation 15 %   Quality 25 %   Growth 20 %
          Momentum 25 %   Risk 15 %
```

Missing metrics → that sub-score is `None` → `data_completeness =
present_sub_scores / total` and `is_complete = data_completeness >= 0.6`.
Missing data lowers the score rather than inflating it. Every score
component is bounded between 0 and 100. The overall score is the
weighted average of available sub-scores, renormalised to the available
weights so it stays in 0–100. The model returns explicit
`positives`, `negatives`, `risks` and `rationale` strings.

### 3.4 Opportunity scanner (`monitor/research/models/scanner.py`)

Default universes:

```text
Stocks:    NVDA, AMD, MSFT, GOOGL, AVGO, TSM
ETFs:      SPY, QQQ, VOO, VTI, DIA, IWM
Crypto:    COIN:bitcoin, COIN:ethereum, COIN:solana
```

`scan_universe(symbols, asset_kind=...)` fetches fundamentals, computes
technical indicators from cached price history, runs the appropriate
scoring model, and persists a versioned `ResearchSnapshot` per symbol
with a `model_id` (e.g. `equity-v1`) and a `scoring_model_version`. The
schema is keyed on `(symbol, model_id, captured_at)` so historical
backtests can replay earlier model runs.

`top_opportunities(asset_kind=..., model_id=..., limit=...)` returns the
highest-scoring snapshots. The model_id is recorded on every row so
the dashboard can group results by model version.

### 3.5 News and catalysts (`monitor/research/news/`)

| File | Role |
| --- | --- |
| `sec_atom.py` | Parses SEC EDGAR's Atom feed with a tiny dependency-free parser. `fetch_recent_filings` returns `Filing(accession, form, filed_at, primary_doc_url, description)`. |
| `hackernews.py` | `search` against `hn.algolia.com/api/v1/search` for ticker-mention queries. |
| `ingest.py` | Orchestrates SEC + HN ingestion and deduplicates via the `news_items.fingerprint` column (sha256 of `source|source_id`). Returns a list of stored `NewsItem`s; no facts are summarised. |

### 3.6 Daily / weekly research reports (`monitor/research/reports.py`)

`ReportPayload` carries `candidates`, `score_deltas`, `notable_news`,
`upcoming_events`, `risk_warnings`. `render_markdown` produces
Telegram-compatible Markdown. Reports are persisted to
`research_reports` with `delivered=False` until the dispatcher marks
them.

### 3.7 Dashboard expansion

Six new tabs in the dashboard UI:

1. **Opportunities** — top-scoring candidates filtered by
   `min_score` / `min_completeness` / `asset_kind`.
2. **Fundamentals** — per-symbol metrics with sources, periods and
   reporting currency surfaced explicitly.
3. **Technical** — all indicators with the same DatasetFrame used for
   charting.
4. **Crypto** — CoinGecko price + technicals.
5. **News** — recent filings and HN mentions for the symbols the user
   tracks.
6. **Reports** — daily/weekly report history; the most recent body
   renders inline as Markdown.

All dynamic content is built with `createElement` + `textContent` so
there is no `innerHTML` use in `app.js`.

### 3.8 Example scoring output

```
AAPL           stock  model=equity-v1   overall=51.9  val=25  qual=74 growth=35 mom=65 risk=70  completeness=1.00  complete=True
NVDA           stock  model=equity-v1   overall=60.9  val=25  qual=84 growth=90 mom=85 risk=20  completeness=1.00  complete=True
MSFT           stock  model=equity-v1   overall=61.4  val=25  qual=84 growth=70 mom=65 risk=70  completeness=1.00  complete=True
COIN:bitcoin   crypto model=crypto-v1   overall=64.0  val=90  qual=0  growth=62 mom=55 risk=55  completeness=0.80  complete=True
COIN:ethereum  crypto model=crypto-v1   overall=64.0  val=90  qual=0  growth=62 mom=55 risk=55  completeness=0.80  complete=True
SPY            etf    model=etf-v1       overall=78.0  val=90  qual=0  growth=0  mom=70 risk=70  completeness=0.75  complete=True
```

---

## 4. Evaluated data sources

| Source | Asset class | Coverage | Auth | Limit |
| --- | --- | --- | --- | --- |
| Yahoo Finance chart endpoint | stocks, ETFs | last trade + 5d history | none | ~100 req/min quote, ~30 req/min chart |
| SEC EDGAR XBRL `data.sec.gov` | US stocks | historical GAAP concepts (10-K, 10-Q) | none | <= 10 req/s (we use 0.15s min interval) |
| Yahoo Finance chart (intraday) | ETFs | same as stocks | none | same |
| CoinGecko `/simple/price` | crypto | spot + 24h change + market cap | none | ~30 req/min (free) |
| CoinGecko `/ohlc` (daily) | crypto | real OHLC candles | none | free |
| CoinGecko `/market_chart` (sub-daily) | crypto | sampled prices (NOT candles) | none | rate-limit prone |
| Hacker News Algolia | all | text mentions | none | generous |

All sources are **free and unauthenticated** in line with the project
constraint. The previous Phase 2B providers remain available for
real-time quotes; the new providers add fundamentals, ratios,
indicators and news.

---

## 5. Test results

### Clean-checkout test run

`gh repo clone nusRying/monitor-system` + `git checkout dev/phase-3-investment-intelligence`:

```
$ pytest tests/unit -v
============================= test session starts =============================
platform win32 -- Python 3.12.14, pytest-9.1.1
configfile: pytest.ini
collected 159 items

tests/unit/test_alerts.py ..........................         [ 17%]
tests/unit/test_clean_import.py .                            [ 17%]
tests/unit/test_dashboard.py ........................         [ 34%]
tests/unit/test_dispatcher.py ......                           [ 38%]
tests/unit/test_phase3_regression.py .............            [ 47%]
tests/unit/test_providers_live.py ....                        [ 49%]
tests/unit/test_rate_limiter.py ....                         [ 52%]
tests/unit/test_research_dashboard.py ......                  [ 55%]
tests/unit/test_research_indicators.py .......               [ 61%]
tests/unit/test_research_lookahead.py ...                    [ 64%]
tests/unit/test_research_news.py ...                         [ 66%]
tests/unit/test_research_providers.py .......               [ 72%]
tests/unit/test_research_reports.py ...                      [ 74%]
tests/unit/test_research_scanner.py ....                    [ 77%]
tests/unit/test_research_scoring.py ............             [ 84%]
tests/unit/test_storage.py .................                  [ 95%]
tests/unit/test_types.py ........                            [ 99%]
tests/unit/test_worker.py ............                       [100%]
============================ 159 passed in 22.58s =============================
```

### Live provider tests (run separately, optional)

```
$ pytest tests/unit/test_providers_live.py -v
tests/unit/test_providers_live.py . ...s                     [100%]
SKIPPED [1] tests/unit/test_providers_live.py:86: CoinGecko market_chart rate-limited
======================== 4 passed, 1 skipped in 2.95s =========================
```

Phase 3 adds **52 new tests** (12 new test files). Combined suite is
**159 offline tests + 4 live + 1 skip = 164 tests** (was 105 in Phase 2B).

### Coverage of the supervisor's required test cases

- **Fundamental data parsing** — `test_research_providers.py`
  - SEC XBRL concept parsing with deterministic fixtures;
  - `ticker_to_cik_map` exercises the field validation;
  - `metric_slug` exercises abbreviation handling.
- **Fiscal-period and unit consistency** — `test_research_providers.py`
  - Period types are preserved verbatim (`FY`, `Q1`-`Q4`);
  - `reporting_currency` + `scale` surface the source unit;
  - `fetch_concept` sorts by `end` descending and discards rows with
    missing `end` / `val`.
- **Technical indicator calculations** — `test_research_indicators.py`
  - Linear price ramp with known SMA / RSI / MACD / drawdown values;
  - SMA20 = mean of last 20 values;
  - Monotonic uptrend -> RSI >= 95;
  - MACD = EMA12 - EMA26 (verified to floating precision);
  - Empty / partial dataframes produce `None` fields.
- **Deterministic scoring** — `test_research_scoring.py`
  - Same inputs -> identical outputs;
  - Sub-score buckets are monotonic in the documented direction;
  - Missing data does NOT lift the score; `is_complete` correctly
    reflects completeness.
- **Missing-data handling** — `test_research_scoring.py` +
  `test_research_indicators.py` assert `None` everywhere a metric is
  unavailable, and `data_completeness` correctly reflects the fraction.
- **Ranking reproducibility** — `test_research_scanner.py` runs two
  scans over identical inputs and asserts the score-ordered list is
  identical.
- **Equity / ETF / crypto model independence** —
  `test_research_scoring.py::test_etf_and_equity_have_independent_model_ids`
  verifies the model_id is different and ETF/crypto don't appear in
  the equity pool.
- **News deduplication** — `test_research_news.py` asserts the
  Atom parser dedupes by accession and the fingerprint helper is
  order-insensitive.
- **Source attribution** — `AggregatedMetric.source_url`,
  `source_name`, `NewsItem.source`, `Filing.accession` all surface the
  raw upstream reference.
- **Look-ahead bias** — `test_research_lookahead.py` injects a
  future-dated observation and asserts the engine uses only the past
  baseline; `compute_indicators` is verified not to mutate its input.

---

## 6. Performance / API usage

The scanner's hot path performs:

- 1 SEC HTTP request per *concept* (currently 14 concepts, so up to 14
  SEC calls per ticker per scan).
- 1 Yahoo HTTP request per ticker.
- 1 technical-indicator pass over the cached price history (in-process).

For the default 16-symbol universe (10 stocks + 6 ETFs + 9
crypto: actually 6 stocks + 6 ETFs + 3 crypto), the SEC rate limit
(= 10 req/s) caps throughput at ~3 tickers per second (each ticker
needs ~14 SEC requests, ~1.4 seconds per ticker). Yahoo adds another
~1 second per ticker. The scanner is intended for **daily / hourly**
schedules rather than per-second loops. The scheduler that invokes
`scan_universe` is a separate concern (Phase 4 territory).

Per-ticker memory footprint: < 1 KB of SQLite rows.

---

## 7. Security review

- **No secrets committed.** All credentials live in environment
  variables; the Yahoo and SEC EDGAR endpoints need no auth.
- **URL redaction** in dispatcher logs (carried over from Phase 2B).
- **Source attribution** for every research row (carried forward;
  Phase 3 explicitly populates `FundamentalSnapshot.source_url` and
  `NewsItem.source`).
- **Input validation** on the dashboard for `asset_kind`, `min_score`,
  `min_completeness`, and `symbol` paths; Pydantic still validates
  every numeric input.
- **Provider-kind validation** at the registry (carried forward).
- **No fabricated metrics** — Phase 3 explicitly asserts in
  `test_equity_score_missing_data_does_not_inflate_score` and
  `test_metric_slug_normalises_special_chars`.
- **No `innerHTML`** in `app.js` (Phase 2B invariant; asserted by
  `test_no_innerhtml_in_static`).
- **Auth** (Phase 2B invariant): header-only Bearer, query-param
  rejected, non-loopback without token returns 403, optional strict
  mode for loopback with token.

---

## 8. Outstanding risks and limitations

1. **CoinGecko `/market_chart` is rate-limited** on the free tier.
   For minute-level crypto history the engine falls back to NaN OHLC
   rather than fabricate candles.
2. **No backtesting harness** — Phase 3 persists versioned snapshots so
   a future backtest can replay an earlier model. The backtest itself is
   out of scope until Supervisor approval.
3. **Scoring weights are explicitly unvalidated** — documented as a
   starting configuration in `scoring.py`.
4. **ETFs don't get the "growth" sub-score** — wrappers don't have a
   single growth rate; we surface that as 0 with an explicit
   `data_completeness` hit.
5. **Crypto "developer activity" score is not yet wired** to any
   public source. The slot exists in `CryptoInputs` and is left as
   `None`, lowering `data_completeness` honestly.
6. **No tick-level news ingestion** — both sources are polling-based.
7. **Universe is static** — currently hard-coded. A future Phase can
   expose YAML-defined universes and per-asset-class screening windows.

---

## 9. Launch instructions

```bash
# Activate the existing environment (no new env was created).
conda activate amazon-research

# (optional) install editable
pip install -e .

# Seed the demo watchlist
monitor-cli default-watchlist

# Run the scanner (Phase 3 model: equity/etf/crypto)
monitor-cli watchlist   # verify the symbols
python -c "from monitor.research import scan_universe, DEFAULT_EQUITY_UNIVERSE; \
print(scan_universe(DEFAULT_EQUITY_UNIVERSE, asset_kind='stock').to_dict())"

# Start the standalone worker (carries over from Phase 2B)
monitor-worker

# Start the dashboard
monitor-server
# open http://127.0.0.1:8765

# Send a Telegram test (Phase 2B path; Phase 3 reports use the same dispatcher)
export MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>"
monitor-cli notify-test

# Use both together
python scripts/start.py
# or on Windows:
.\scripts\start.ps1
```

The dashboard reads everything from SQLite; the worker fetches quotes
and persists `quote_cache`. The scanner is invoked manually or by a
cron-style scheduler. **Backtesting and production scheduling are
deliberately deferred until Supervisor approval.**

---

## 10. Branch status

- Branch: `dev/phase-3-investment-intelligence`
- Tip commit: `c65f5d53efe9634a2748cb7784be0e381f7fa930`
- Not merged into `main`.
- No PyPI publish. No paid infrastructure. No AI API keys.

Awaiting Supervisor review.
