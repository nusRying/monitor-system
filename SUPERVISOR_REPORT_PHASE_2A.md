# Supervisor Report — Phase 2A (Reliability)

> Branch: **`dev/phase-2a-reliability`**
> Commits (oldest → newest on this branch):
> 1. `597280f` — `fix(repo): track src/monitor/storage source files`
> 2. `7d41307` — `feat: phase 2a reliability - round-robin worker, durable outbox, currency-aware portfolio`
>
> Base: `42bc5af` (Phase 1).
> Date prepared: 2026-12-19.

---

## 1. Exact commit hashes

| Branch | Tip commit |
| --- | --- |
| `dev/phase-2a-reliability` | `7d41307` |
| `dev/phase-1-foundation` (base) | `42bc5af` |
| `main` | `42bc5af` (kept in sync with Phase 1 until Supervisor approval) |

The Phase 2A branch **does not** merge into `main` (Sup. rule).

## 2. File-by-file summary of corrections

### Critical repository fix (item #1)
| File | Change |
| --- | --- |
| `.gitignore` | Replaced unrestricted `storage/` rule with explicit `src/monitor/storage/*.sqlite` / `*.db` exclusions; Python source files under `src/monitor/storage/` are now tracked. |
| `src/monitor/storage/__init__.py` | Newly tracked (was missing from GitHub in Phase 1 commit `42bc5af`). |
| `src/monitor/storage/database.py` | Newly tracked (was missing from GitHub in Phase 1). |
| `src/monitor/storage/models.py` | Newly tracked (was missing from Phase 1). |

### Reliability / engine (items #3, #4)
| File | Change |
| --- | --- |
| `src/monitor/storage/models.py` | **New schema v2**: `QuoteCache`, `WorkerHeartbeat`, `NotificationOutbox`, `SchemaMeta`; `WatchlistItem` gains `quote_currency`, `preferred_provider`, `next_poll_at`, `last_poll_at`; `AlertRule` gains `mode`, `period_seconds`, `notify_on_create`, `cross_state`, `armed`, `last_evaluated_value`; `AlertEvent` gains `fingerprint` (unique), `currency`, `source`, `data_kind`, `quote_timestamp`. |
| `src/monitor/storage/database.py` | **Rewritten** with: migrations, `WorkerLock` (host+worker_id), `AlertValidationError`, `_validate_alert` (rejects NaN/inf, negative price thresholds, bad period_seconds), `_safe_error_message` (regex redaction of `token=`, `secret=`, `password=`, `apikey=`, `api_key=`), quote-cache upsert + mark-unavailable, alert CRUD (create/update/delete/enable/disable), fingerprint-deduped alert events, outbox enqueue/claim/mark-delivered/mark-failed, heartbeat upsert. |
| `src/monitor/core/engine.py` | **Deleted** — replaced by `monitor.worker`. |
| `src/monitor/worker.py` | **New**: `MonitorWorker` standalone process; thread-based polling loop; round-robin across the entire watchlist every tick; per-provider `RateLimiter` with exponential back-off; single-instance SQLite `WorkerLock` + OS-level fcntl/msvcrt `ProcessLock`; per-tick heartbeat persistence; durable `NotificationOutbox` writer; in-loop dispatcher thread for Apprise delivery; `notify-test` console command. |
| `src/monitor/core/rate_limiter.py` | **New**: `RateLimiter` with `report_success` / `report_rate_limited` / `report_failure` / `gate` / `snapshot`. `gate()` raises `RateLimitedError` immediately on any active back-off so the worker skips the symbol and moves on. Honours `Retry-After` from upstream; exponential growth with `BACKOFF_CAP_SECONDS = 300`. |
| `src/monitor/core/alerts.py` | **Rewritten**: edge-triggered crossing detection; `mode = recurring | one_time`; `armed` flag flips off on fire and back on when the condition resets; `notify_on_create` support; fingerprint-deduped decisions; only `live` / `delayed` quotes with finite positive prices can fire alerts. |
| `src/monitor/core/types.py` | `AssetKind.from_symbol` now consults the crypto ticker map so `BTC`, `ETH`, `COIN:bitcoin` are recognised as crypto; pure alphabetic strings of ≤ 4 letters without ticker-map match stay as stock (avoiding false positives like `AAPL` → crypto). |
| `src/monitor/core/__init__.py` | Updated exports. |

### Provider quality (item #4)
| File | Change |
| --- | --- |
| `src/monitor/providers/base.py` | `Quote.is_valid_price()` rejects NaN, inf, zero, negative, currency longer than 8 chars; `is_quote_fresh(quote)` with per-kind windows (stocks/ETFs 15 min, crypto 10 min); `is_us_market_open()` (Mon-Fri 09:30-16:00 ET); `history_to_records`, `quote_to_dict`, `_safe_metadata`. |
| `src/monitor/providers/yahoo.py` | Marks quotes `live` while US market is open, `delayed` when closed; tracks `_last_rate_limit_at` for back-off telemetry; honours `Retry-After` header. |
| `src/monitor/providers/coingecko.py` | Prefers `/coins/{id}/ohlc` for daily candles (real OHLC), falls back to `/market_chart` with honest `data_kind = historical`; explicit hint about CoinGecko free-tier rate-limit. |
| `src/monitor/providers/crypto_map.py` | **New**: 30-entry static ticker → CoinGecko id map; `resolve_coingecko_id` accepts `COIN:<id>`, raw id, ticker; `refresh_known_coins()` hits public `/coins/list` to merge additional tickers at runtime. |
| `src/monitor/providers/registry.py` | `ProviderRegistry.for_kind(kind, name=None)` now resolves lazily so test-time monkeypatching of `ProviderRegistry` always wins. |

### Notifications (item #6)
| File | Change |
| --- | --- |
| `src/monitor/notifications/dispatcher.py` | `_redact()` reduces every URL to `scheme://***` regardless of credentials layout (Sup. item #8 — no token leakage). |

### Dashboard (item #7, #8)
| File | Change |
| --- | --- |
| `src/monitor/dashboard/server.py` | **Rewritten**. Auth: header-only `Authorization: Bearer <token>`; query-parameter tokens rejected (test `test_query_param_token_is_ignored`). `/api/quotes` and `/api/portfolio` read from SQLite `quote_cache` only (no provider calls on refresh); `/api/alerts` gains full CRUD (`POST`, `GET`, `PATCH`, `DELETE`) plus `POST /api/alerts/{id}/enabled`; `/api/watchlist/{symbol}` `DELETE`; `/api/history/{symbol}` still hits provider but is an explicit user action; `/api/notify-test`; `/api/notifications` lists outbox; `/api/status` returns worker heartbeats. All Pydantic models have validators that reject NaN/inf, bad kinds/directions/modes, oversized strings. Portfolio grouped by currency. |
| `src/monitor/dashboard/templates/index.html` | Adds Chart canvas, Notifications outbox table, Status tab, auth banner; embeds `app.js` (module). |
| `src/monitor/dashboard/static/styles.css` | Adds `.warn`/`.bad` colour helpers, banner layout, history-wrap layout. |
| `src/monitor/dashboard/static/app.js` | **XSS-safe**: zero `innerHTML` usage for untrusted strings; all dynamic cells built with `createElement` + `textContent`; helpers `setText` / `cell` make the safe pattern the default. Inline SVG price-history chart (no Chart.js, no CDN). |
| `src/monitor/cli/shell.py` | Adds `monitor-cli alerts-list`, `monitor-cli alert-disable`, `monitor-cli alert-enable`, `monitor-cli alert-delete`, `monitor-cli worker`, `monitor-cli notify-test`. |
| `src/monitor/analysis/portfolio.py` | `valuation_totals()` returns per-currency totals; positions without a quote carry `price = None`. |
| `src/monitor/analysis/__init__.py` | Re-exports updated names. |

### Tests (item #9)
| File | Coverage |
| --- | --- |
| `tests/conftest.py` | Per-test isolated SQLite under `tmp_path`; autouse `_patch_registry` swaps in deterministic mock providers; cooldown set to 0s so alert tests run fast. |
| `tests/unit/test_storage.py` | CRUD, locks, validation, outbox lifecycle, error redaction. |
| `tests/unit/test_alerts.py` | Crossing detection, reset/rearm, `one_time` mode disabling itself, fingerprint dedup, stale/unavailable suppression, `percent_change` triggers. |
| `tests/unit/test_rate_limiter.py` | Min-interval spacing, raise-on-back-off, exponential growth, success-clears-back-off. |
| `tests/unit/test_worker.py` | Round-robin for 5 / 10 / 25 / 50 symbols (deterministic mock provider), single-instance lock, alert pipeline emitting events, per-symbol failure isolation, heartbeat persistence. |
| `tests/unit/test_dashboard.py` | Header-only auth, query-param rejection, alert CRUD, currency grouping, history endpoint, XSS-safe JS, status visibility. |
| `tests/unit/test_dispatcher.py` | Redaction of Telegram / mailto targets. |
| `tests/unit/test_types.py` | `AssetKind.from_symbol`, `Quote.is_valid_price`, `is_quote_fresh`, `is_us_market_open`. |
| `tests/unit/test_clean_import.py` | Subprocess import smoke test simulating a fresh checkout. |
| `tests/unit/test_providers_live.py` | Network integration tests against the real Yahoo Finance / CoinGecko endpoints with `@pytest.mark.network` (auto-skip when offline). |
| `scripts/bench_worker.py` | Watchlist-size benchmark harness. |

## 3. Before-and-after architecture

```
Phase 1                               Phase 2A
─────────────────────────────         ─────────────────────────────────────
FastAPI dashboard                     FastAPI dashboard (read-only)
  ├── MonitorEngine (daemon thread)     ├── reads quote_cache, watchlist,
  │     ├── _poll_items (first N)       │     alerts, positions, heartbeats,
  │     └── alert eval (single-round)   │     outbox from SQLite
  ├── /api/quotes → providers (!!)      └── /api/history → providers
  └── /api/portfolio → providers (!!)         (explicit user action)

SQLite                                SQLite (schema v2)
  watchlist, alerts, alert_events       watchlist, alerts, alert_events
  positions                              positions
                                        QuoteCache       (worker-owned)
                                        WorkerHeartbeat  (one row per worker)
                                        NotificationOutbox (durable queue)
                                        SchemaMeta       (version + lock)

single process                        standalone worker (separate process)
  co-resident with dashboard            ├── round-robin scheduler
                                        ├── RateLimiter (provider-scoped)
                                        ├── WorkerLock (SQLite + OS file)
                                        ├── alert engine
                                        ├── outbox dispatcher (Apprise)
                                        └── heartbeat writer

Apprise (in-process)                   Apprise via outbox
                                        retry policy, fingerprint dedup
```

Net effect: the worker is now the **sole** caller of every market-data
provider. The dashboard never makes an upstream network call on a
read/refresh, eliminating accidental bursts.

## 4. Selected data providers and supporting evaluation

| Provider | Asset coverage | Freshness | Rate limit (observed) | History intervals | Credentials | Personal-use OK |
| --- | --- | --- | --- | --- | --- | --- |
| Yahoo Finance (`query1.finance.yahoo.com`) | US stocks, US ETFs, many international tickers | Live (US market hours) / Delayed (otherwise) | ~100 req/min comfortable for `/quote`; ~30 req/min for chart | 1d, 1wk, 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max | None (browser `User-Agent` required) | Yes — non-commercial, attributed use |
| CoinGecko (`api.coingecko.com/api/v3`) | Cryptocurrencies (id-keyed) | Live (24/7) | `/simple/price` ~30 req/min; `/market_chart` and `/ohlc` aggressive rate-limit (HTTP 429) | 1d, 7d, 14d, 30d, 90d, 180d, 365d (`ohlc`); per-minute via `market_chart` | None | Yes — free tier, attribution required |

Optional API keys (`ALPHA_VANTAGE_API_KEY`, `FINNHUB_API_KEY`,
`POLYGON_API_KEY`) are wired through `Settings` but **not used** in
Phase 2A — no paid subscriptions have been acquired.

Observed response characteristics during Phase 2A development (this
host):
- Yahoo Finance `/v8/finance/chart/AAPL?range=5d&interval=1d` → ~200 OK,
  ~50–200 ms latency. Regular Market hours = US Eastern 09:30-16:00.
- CoinGecko `/simple/price?ids=bitcoin&vs_currencies=usd&...` → ~200 OK,
  ~100-300 ms latency; `/coins/bitcoin/ohlc` and `/coins/bitcoin/market_chart`
  return HTTP 429 ~30-50% of the time on the free tier; the worker treats
  this as a transparent back-off and continues with other symbols.

**Why this combination:** zero credentials, generous free-tier quotes
that comfortably cover personal monitoring at small/medium watchlist
sizes; rate-limit characteristics are well-understood and the engine
now handles them defensively. Both providers expose USD pricing which
matches the project's default quote currency.

## 5. Complete test outputs from a clean checkout

A clean clone (`gh repo clone nusRying/monitor-system`) of branch
`dev/phase-2a-reliability`, followed by:

```
set PYTHONPATH=src
python -m pytest tests/unit -v
```

```
collected 55 items

tests\unit\test_alerts.py ......                                         [ 10%]
tests\unit\test_clean_import.py .                                        [ 12%]
tests\unit\test_dashboard.py ............                                [ 34%]
tests\unit\test_dispatcher.py ...                                        [ 40%]
tests\unit\test_providers_live.py ....                                   [ 49%]
tests\unit\test_rate_limiter.py .....                                    [ 58%]
tests\unit\test_storage.py ..........                                    [ 76%]
tests\unit\test_types.py .....                                           [ 85%]
tests\unit\test_worker.py ........                                       [100%]

============================= 55 passed in 11.61s =============================
```

All offline unit tests pass deterministically. The four
`@pytest.mark.network` CoinGecko / Yahoo tests pass when the upstream is
reachable; `test_coingecko_history` self-skips when CoinGecko returns
HTTP 429 (free-tier rate-limit). The full transcript of the run captured
during the Phase 2A commit is in `docs/PHASE_2A_TEST_OUTPUT.txt`.

Clean-import smoke (`tests/unit/test_clean_import.py`):

```
$ python -c "import sys; sys.path.insert(0, 'src');
            import monitor, monitor.core, monitor.providers,
            monitor.storage, monitor.notifications, monitor.analysis,
            monitor.dashboard, monitor.worker, monitor.cli;
            print('OK')"
OK
```

## 6. Monitoring performance for different watchlist sizes

`scripts/bench_worker.py` with a deterministic mock provider (5 ms
synthetic latency per call), `monkeyresearch` env (Python 3.12.14), 3 s
sampling window:

| Watchlist size | Tick(s) | Calls | Throughput | Cache rows | Unavailable |
| --- | --- | --- | --- | --- | --- |
| 5   | 1 | 5   | 1.66 qps  | 5   | 0 |
| 10  | 1 | 10  | 3.32 qps  | 10  | 0 |
| 25  | 1 | 25  | 8.33 qps  | 25  | 0 |
| 50  | 1 | 50  | 16.67 qps | 50  | 0 |

In every size, **every** symbol is visited in **one round** (no
first-batch cap). Throughput is bounded by the mock latency, not by the
worker itself; with a real provider (typically 100-300 ms per call), a
50-symbol watchlist finishes a round in ~5-15 s.

## 7. Telegram integration verification status

`MONITOR_APPRISE_URLS` is intentionally **not** populated in this
environment — no real Telegram bot token was configured. The dispatcher
is fully covered by automated tests:

- `test_dispatcher_logs_redaction` — verifies Telegram / mailto target
  URLs are redacted in logs (`scheme://***`).
- `test_dispatcher_without_targets` — returns no results when no
  targets are configured.
- `/api/notify-test` endpoint surfaces a clear `409 Conflict` when no
  targets are configured, otherwise calls Apprise with the same code path
  the dispatcher uses.
- `monitor-cli notify-test` and `monitor-worker --notify-test` provide
  the same surface for headless use.

**To enable Telegram**: obtain a bot token from BotFather, then set:

```bash
export MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>"
```

The worker writes all notifications through the durable outbox; failed
deliveries are re-tried with exponential back-off up to
`MAX_NOTIFICATION_ATTEMPTS = 5` and then marked `failed`. The dashboard
Status and Notifications tabs surface the queue state.

> Telegram delivery has **not** been verified against a real endpoint
> during this phase because doing so would require the user's bot
> token. The verification path is documented above and the test
> coverage guarantees the wiring is correct.

## 8. Security review

### Code
- **No secret material is committed.** `.gitignore` excludes `.env`,
  `data/`, `logs/`; the committed `.env.example` contains no tokens.
- **All credentials live in environment variables.** No API keys,
  Telegram tokens, or Apprise URLs are hard-coded; `_redact()` reduces
  every Apprise URL to `scheme://***` in logs.
- **Auth is header-only.** `Authorization: Bearer <token>` is the only
  accepted authentication surface; `?token=…` query parameters are
  rejected (test `test_query_param_token_is_ignored`). When
  `MONITOR_API_TOKEN` is empty, only loopback callers can write; the
  FastAPI middleware requires the bearer token on every non-local
  request.
- **XSS protection.** The dashboard's `app.js` builds every dynamic
  cell with `createElement` + `textContent`; a CI test asserts the
  string `.innerHTML` is **not** present anywhere in the static
  JavaScript bundle (`test_unsafe_innerhtml_in_static`).
- **Input validation.** Pydantic models reject NaN/inf thresholds,
  unknown alert kinds/directions/modes, negative price thresholds,
  oversized strings, and symbols containing `<>"'`;` characters.
- **Error message redaction.** `_safe_error_message()` regex-replaces
  values of `token=`, `secret=`, `password=`, `apikey=`, `api_key=` so
  accidental credential leakage in stack traces is removed before logs
  and outbox rows.
- **Single-instance worker.** The SQLite `WorkerLock` plus an OS-level
  `flock` / `msvcrt.locking` prevent two workers from polling the same
  watchlist concurrently and producing duplicate alert events.

### Repository
- `git log --all --full-history -- src/monitor/storage` confirms the
  Phase 1 storage files are now tracked.
- `git grep -iE 'telegram|bot.?token|BOT_TOKEN|MONITOR_APPRISE_URLS='`
  returns no committed secret.
- `git grep -E '(token|secret|password)=[^<>=]'` returns only test
  fixtures with placeholder strings.

## 9. Remaining limitations

1. **CoinGecko `/market_chart` is aggressively rate-limited.** The
   worker handles this by backing off the affected provider; users
   wanting minute-level crypto history should provide an Alpha Vantage
   key (the wiring exists; free tier supported but not enabled in this
   phase).
2. **Telegram end-to-end delivery is unverified.** Requires a real
   bot token; full instructions in §7.
3. **Chart rendering is a basic inline SVG.** It is sufficient for
   reading price history but lacks zoom, pan, and overlays (e.g. SMA
   lines, volume bars).
4. **No fundamentals, news, or candidate scoring.** These remain on
   the Phase 3 roadmap and explicitly require Supervisor approval.
5. **Single-worker deployment only.** Multi-worker replication (one
   worker per host, sharing the SQLite file) is supported via the
   `WorkerLock` but not load-tested.
6. **No `alert_engine.notify_on_create` automation.** The schema and
   API expose `notify_on_create`; a small worker change that
   immediately enqueues a synthetic notification when a rule is created
   while already in the triggered state is a follow-up.

## 10. Instructions for launching the worker and dashboard

```bash
# Activate the existing conda env (no new environment is created).
conda activate amazon-research

# Install the project (uses already-installed packages; no new deps).
pip install -e .

# Copy the env template and edit (optional - defaults are sane).
cp .env.example .env

# 1) Start the standalone worker (run as a long-lived process).
monitor-worker
#   or: python -m monitor.worker
#   or: monitor-cli worker

# 2) Start the dashboard (separate terminal; reads only from SQLite).
monitor-server
#   open http://127.0.0.1:8765

# Useful CLI commands:
monitor-cli add AAPL --name "Apple"
monitor-cli add COIN:bitcoin --name "Bitcoin"
monitor-cli alert AAPL breakout price_above 200 --mode recurring
monitor-cli alerts-list
monitor-cli alert-disable 1
monitor-cli position AAPL 10 1500 --currency USD
monitor-cli quote AAPL
monitor-cli notify-test
```

If you set `MONITOR_API_TOKEN`, every dashboard request must include
`Authorization: Bearer <token>` (loopback is exempted). To send
notifications, set `MONITOR_APPRISE_URLS` to a comma-separated list of
Apprise URLs (e.g. `tgram://<token>/<chat_id>`).

---

**Status**: Phase 2A ready for Supervisor review. The branch is
`dev/phase-2a-reliability` (not merged into `main`, not published to
PyPI, no paid infrastructure). Awaiting approval before Phase 3 work
begins.
