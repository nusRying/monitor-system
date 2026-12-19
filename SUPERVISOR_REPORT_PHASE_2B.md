# Supervisor Report — Phase 2B (Final Core Reliability)

> Branch: **`dev/phase-2b-core-validation`**
> Branched from: **`dev/phase-2a-reliability`** (`ad6852d1`).
> Date prepared: 2026-12-19.

## 1. Exact commit hashes

| Tip | Branch |
| --- | --- |
| `cabc50135bf85ac59cacae2eff0ef4b57aeb46a9` | `dev/phase-2b-core-validation` |
| `ad6852d1f1f0c1e26078c13d4718ebae3bc84c33` | `dev/phase-2a-reliability` (base) |
| `42bc5af8c1de058030122e17344ae0e567de4304` | Phase 1 |

Two commits ship in this branch (on top of `ad6852d`):

1. **`9771218` — `feat: phase 2b core reliability corrections`**
   26 files changed, +3653 / -1075. The full Phase 2B implementation.
2. **`cabc501` — `test(live): treat CoinGecko 'unavailable' quote as skip`**
   Adjusts the live integration test to skip when the upstream returns
   an unavailable quote (which is correct behaviour, not a failure).

This branch is **not** merged into `main`; no PyPI publish, no paid
infrastructure.

## 2. File-by-file summary of corrections

### Critical repository fix (Sup. #1)
| File | Status |
| --- | --- |
| `src/monitor/storage/models.py` | **Re-tracked** (was missing from `42bc5af` in Phase 1). Now schema v3. |
| `src/monitor/storage/database.py` | **Re-tracked**; rewritten with migrations, atomic alert pipeline, worker lease, FX-or-unavailable. |
| `src/monitor/storage/__init__.py` | **Re-tracked**; public exports updated. |

### Database (Sup. #1, #4)
| File | Change |
| --- | --- |
| `src/monitor/storage/models.py` | New `QuoteCache.price` nullable (NULL = unavailable), `PriceObservation` table, `WorkerHeartbeat.polls_skipped` + `pid`, `NotificationOutbox.destination_id` + `locked_by` + `locked_at`, `AlertRule` gains `mode`/`period_seconds`/`notify_on_create`/`armed`/`cross_state`/`last_evaluated_value`/`last_fired_value`/`updated_at`, `AlertEvent` gains `currency`/`source`/`data_kind`/`quote_timestamp`/`fingerprint`/`outbox_id`. |
| `src/monitor/storage/database.py` | `migrate()` is now transactional and idempotent; backup before mutation; column additions to Phase 1 tables; `record_alert_with_outbox()` writes event + outbox in one transaction; `claim_pending_notifications()` uses worker-id lease; `outbox_stats()` aggregates status counts; `freshness_status()` recomputes freshness on read; `prune_observations()` cleans old history; `_safe_error_message()` and `_safe_url()` redact credentials. |
| `src/monitor/storage/__init__.py` | Exports `SCHEMA_VERSION=3`, `OUTBOX_LEASE_SECONDS`, `_safe_error_message`, `_safe_url`, new CRUD. |

### Alert engine (Sup. #2, #5)
| File | Change |
| --- | --- |
| `src/monitor/core/alerts.py` | `evaluate_alerts(quotes_by_symbol, *, now=None, trigger_on_create=False)` returns only fired decisions; `percent_change` queries `PriceObservation` for the baseline inside `period_seconds`; `notify_on_create=False` suppresses the first synthetic crossing so already-satisfied conditions do NOT fire spuriously. |
| `src/monitor/core/types.py` | `AssetKind.from_symbol` consults the crypto ticker map first so `BTC`/`ETH` resolve correctly while `AAPL` stays a stock. |

### Providers (Sup. #4)
| File | Change |
| --- | --- |
| `src/monitor/providers/base.py` | `Quote.price` can be `None`; `is_valid_price()` returns False for NaN/inf/zero/negative; `FRESHNESS_WINDOWS` per asset kind; `is_us_market_open()` uses `zoneinfo` for DST-aware NY hours; `history_to_records`, `quote_to_dict`, `_safe_metadata` filter unsafe values. |
| `src/monitor/providers/yahoo.py` | Marks `data_kind=live` while US market is open, `delayed` when closed; **returns `Quote(price=None, data_kind=unavailable)`** when the upstream is empty; honours `Retry-After`. |
| `src/monitor/providers/coingecko.py` | `/ohlc` preferred for daily candles (real OHLC); `/market_chart` fallback; `/simple/price` returns the spot observation with `is_ohlc=False` metadata; unavailable responses return `price=None`. |
| `src/monitor/providers/crypto_map.py` | **New**: 30-entry ticker → CoinGecko id map; `resolve_coingecko_id()` accepts `COIN:<id>` / raw id / ticker; `refresh_known_coins()` merges from `/coins/list`. |
| `src/monitor/providers/registry.py` | `validate_provider_selection(kind, name)` rejects mismatches at the boundary; `for_kind()` raises `ProviderError` when the chosen provider does not support the requested kind. |

### Notifications (Sup. #3, #6, #8)
| File | Change |
| --- | --- |
| `src/monitor/notifications/dispatcher.py` | `Destination` dataclass carries `url_id` (non-reversible) + `url` (in-memory); `NotificationDispatcher.__init__` logs only the scheme + destination_id on failure (never the URL); `NotificationResult.target` is the destination_id; `_safe_error_message()` scrubs `token=`, `secret=`, `password=`, `apikey=`, `api_key=`, `scheme://...` URLs and Telegram-shaped bot tokens. |
| `src/monitor/notifications/__init__.py` | Exports `Destination`. |

### Worker (Sup. #3, #5)
| File | Change |
| --- | --- |
| `src/monitor/worker.py` | `MonitorWorker` is fully standalone. Round-robin across the entire watchlist per `MONITOR_POLL_INTERVAL_SECONDS`; per-provider `RateLimiter`s so one provider's rate-limit never blocks another; `PerProviderLimiters` for isolation; `--once` runs a single round on the calling thread and exits (no overlap with a background thread); locks released only after every thread has joined; `polls_succeeded` / `polls_failed` / `polls_skipped` are tracked separately; `notify_on_create_for(alert_id)` triggers an immediate evaluation; observation pruning each tick. |
| `src/monitor/core/rate_limiter.py` | Already raises `RateLimitedError` immediately when a back-off window is active (carried over from Phase 2A). |

### Dashboard (Sup. #6, #7, #8)
| File | Change |
| --- | --- |
| `src/monitor/dashboard/server.py` | Header-only `Authorization: Bearer ...` auth; **non-loopback requests without `MONITOR_API_TOKEN` set return 403** (verified by `test_non_loopback_without_token_is_rejected`); query-param tokens are **never** accepted; `WatchlistAddRequest` rejects unknown providers; cross-currency portfolio positions are flagged `valuation_unavailable=True` with `valuation_reason="cross_currency:USD->EUR"`; missing quotes carry `valuation_reason="missing_quote"` and the totals exclude them so totals never report a partial sum as complete; `/api/history` reports `data_kind="historical"` + `actual_interval`; freshness is recomputed on every dashboard read via `db.freshness_status()`; all error messages are passed through `_safe_error_detail()`; static JS contains zero `innerHTML`. |
| `src/monitor/dashboard/static/app.js` | XSS-safe: every dynamic cell built with `createElement` + `textContent`; auth banner reads/sends bearer via `Authorization` header (never query-param); inline SVG history chart; chart tab; outbox tab. |
| `src/monitor/dashboard/templates/index.html` | Adds tabs for History, Outbox; auth banner with bearer input; clear "what is this" labels. |
| `src/monitor/dashboard/static/styles.css` | Adds `.warn` / `.bad` classes; banner layout; `#history-wrap` layout. |

### Analysis / CLI / Usability (Sup. #6, #7)
| File | Change |
| --- | --- |
| `src/monitor/analysis/portfolio.py` | `value_positions(quotes, positions, fx_rates=None)` returns positions with `valuation_unavailable` + `valuation_reason`; `valuation_totals()` excludes `valuation_unavailable` positions from totals so the dashboard never reports a partial sum as complete. |
| `src/monitor/analysis/__init__.py` | Exports `valuation_totals` (replaces `portfolio_totals`). |
| `src/monitor/cli/shell.py` | Adds `prune-observations`, `default-watchlist` (NVDA, AMD, MSFT, GOOGL, AVGO, TSM, BTC, ETH, SOL), `schema-info`; `--no-notify-on-create` flag; `--once` runs the round inline. |
| `src/monitor/cli/server.py` | Unchanged. |
| `scripts/start.ps1` / `scripts/start.py` | **New**: launch worker + dashboard together using the existing `amazon-research` conda environment; no new env. |
| `docs/TELEGRAM_SETUP.md` | **New**: step-by-step Telegram bot setup, Apprise URL format, `notify-test` verification, target prices guide. |
| `README.md` | Updated to describe the two-process architecture, Telegram section, monitor-worker vs monitor-server. |
| `.env.example` | Adds `MONITOR_POLL_INTERVAL_SECONDS` guidance. |

### Tests (Sup. #9)
| File | Coverage |
| --- | --- |
| `tests/conftest.py` | Per-test isolated data dir + autouse fake provider. |
| `tests/unit/test_types.py` | Asset-kind inference, `Quote.is_valid_price`, `is_quote_fresh`, DST-aware `is_us_market_open` (winter + summer). |
| `tests/unit/test_storage.py` | CRUD, schema_version row, fresh-DB schema_version=3, freshness on read, **Phase 1 -> v3 migration preserves data + creates backup**, **idempotent migration**, **existing-user DB preserved**, atomic alert + outbox, alert_event_exists dedup, lease-based claim, lease re-claim after stale, observation CRUD, prune, validation (bad kind/direction, NaN, negative), worker lock + stale reclaim, currency validation, error redaction. |
| `tests/unit/test_alerts.py` | Price crossing above/below (recurring + one_time), stale-quote suppression, fingerprint dedup, percent_change no-history no-fire, **5-min window**, **1-hour window**, **5-min vs 1-hour distinguished**, stale observation not used as baseline, **irregular polling intervals**, **worker restart recovery**, **notify_on_create off** does not fire immediately, **notify_on_create on** does fire immediately, invalid kind/direction combo rejected. |
| `tests/unit/test_rate_limiter.py` | Spacing, raise-on-back-off, exponential growth, success-clears-back-off. |
| `tests/unit/test_worker.py` | Round-robin for 5/10/25/50 symbols, per-provider isolation, two-worker lock refusal, atomic alert pipeline emits event + outbox, **lock released after threads join**, **`--once` runs inline**, polls_succeeded/failed/skipped counted separately, restart recovery, **notify_on_create flow**, per-provider rate limiters isolate. |
| `tests/unit/test_dashboard.py` | Index served, **non-loopback without token -> 403**, **query-param token ignored**, bearer required for non-localhost, invalid provider selection rejected, invalid provider for kind rejected, quotes from cache only, **unavailable quote returns null price**, **FX-or-unavailable currency mismatch**, **missing quote marks unavailable**, complete valuation marker, alert invalid kind/direction rejected, full CRUD, **no `innerHTML` in static JS**, history endpoint uses provider with `data_kind=historical` + `actual_interval`. |
| `tests/unit/test_dispatcher.py` | No targets, destination_id non-reversible, **logs redact token in result**, **init exception does not leak URL**, **failed delivery error doesn't include URL/token**, multiple destinations have distinct ids. |
| `tests/unit/test_providers_live.py` | Network integration tests against real Yahoo + CoinGecko (auto-skip on rate-limit). |
| `tests/unit/test_clean_import.py` | Subprocess clean-import smoke test. |
| `scripts/bench_worker.py` | Watchlist-size benchmark for 5/10/25/50 symbols. |

## 3. Before-and-after architecture

```
Phase 2A                                        Phase 2B
──────────────────────────────                 ───────────────────────────────────────
SQLite (v2)                                    SQLite (v3)
  watchlist, alerts, alert_events                watchlist, alerts, alert_events
  positions                                      positions
  quote_cache (price NOT NULL, can               quote_cache (price NULLABLE → null
    fabricate zero on "unavailable")                = "unavailable"; no fake zero)
  worker_heartbeat (no polls_skipped,             worker_heartbeat (polls_skipped + pid)
    no pid)
  notification_outbox (URL stored,                 notification_outbox (only safe
    no lease)                                       destination_id; worker-id lease)

Worker
  in-process daemon thread                        Standalone MonitorWorker process
  "first N per tick" cap                          True round-robin over entire watchlist
  coalesced cooldown                             Edge-triggered crossing with rearm
  compare against last poll                       percent_change over real PriceObservation
                                                  inside period_seconds window
  one_in_flight rate limiter per symbol            Per-provider rate limiters
  URL in logs / outbox                            Opaque destination_id everywhere
  non-atomic alert pipeline                       Atomic event + outbox transaction

Dashboard
  query-param token accepted (!!)                Query-param token IGNORED
  innerHTML use present                          Zero innerHTML in static JS
  freshness on write only                         Freshness recomputed on read
  total_cost summed across currencies (!!)        valuation_unavailable + per-currency
                                                  totals; is_complete flag
  provider compatibility not validated           validate_provider_selection at boundary
```

## 4. Selected data providers and supporting evaluation

| Provider | Coverage | Freshness | Rate limit (observed) | History intervals | Credentials |
| --- | --- | --- | --- | --- | --- |
| Yahoo Finance | US stocks, US ETFs, many international tickers | `live` while US market is open, `delayed` when closed | ~100 req/min quote, ~30 req/min chart | 1d, 1wk, 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max | None (browser UA) |
| CoinGecko | Cryptocurrencies (id-keyed) | `live` (24/7) | `/simple/price` ~30 req/min; `/ohlc` and `/market_chart` aggressive 429 | 1d, 7d, 14d, 30d, 90d, 180d, 365d (`ohlc`) | None |

CoinGecko returns `/simple/price` spot observations only; we **never**
label those as OHLC candles. `metadata.is_ohlc=False` is exposed.

Yahoo Finance returns the last traded price; the worker now marks
`data_kind=live` only when the US market is open and `delayed`
otherwise (verified by `tests/unit/test_types.py::test_us_market_open_*`).

Both providers fail safely — when no data is available the worker
stores `price=None, data_kind=unavailable, is_fresh=False` so the
dashboard renders an explicit "n/a" rather than a fabricated zero.

## 5. Complete test outputs from a clean checkout

`gh repo clone` into a temp directory and:

```
$ pytest tests/unit -v
============================= test session starts =============================
platform win32 -- Python 3.12.14, pytest-9.1.1, pluggy-1.6.0
rootdir: C:\Users\Umair\AppData\Local\Temp\opencode\monitor-system-clean
configfile: pytest.ini
plugins: anyio-4.15.1, langsmith-0.4.4, platformdirs-4.12.4
collected 92 items

tests\unit\test_alerts.py .                                                 [  1%]
...............                                                          [ 17%]
tests\unit\test_clean_import.py .                                        [ 18%]
tests\unit\test_dashboard.py .                                           [ 19%]
.................                                                        [ 38%]
tests\unit\test_dispatcher.py .                                          [ 39%]
......                                                                   [ 45%]
tests\unit\test_providers_live.py .                                      [ 46%]
...s                                                                     [ 51%]
tests\unit\test_rate_limiter.py .                                        [ 52%]
....                                                                     [ 56%]
tests\unit\test_storage.py .                                             [ 57%]
.................                                                        [ 76%]
tests\unit\test_types.py .                                               [ 77%]
........                                                                 [ 85%]
tests\unit\test_worker.py .                                              [ 86%]
............                                                             [100%]

SKIPPED [1] tests\unit\test_providers_live.py:84: CoinGecko market_chart rate-limited
======================= 91 passed, 1 skipped in 19.04s =======================
```

Live network tests (run separately against real Yahoo / CoinGecko):

```
$ pytest tests/unit/test_providers_live.py -v
============================= test session starts =============================
collected 5 items
tests\unit\test_providers_live.py ...ss                                  [100%]

SKIPPED [1] tests\unit\test_providers_live.py:72: CoinGecko returned no data for this symbol
SKIPPED [1] tests\unit\test_providers_live.py:86: CoinGecko market_chart rate-limited
======================== 3 passed, 2 skipped in 2.61s =========================
```

Optional `tests/unit/test_providers_live.py` is auto-skipped when the
upstream is rate-limited (CoinGecko's free tier) or unreachable.

## 6. Monitoring performance for different watchlist sizes

`scripts/bench_worker.py` — synthetic 5 ms latency, 3 s sampling window,
fresh `amazon-research` conda env (Python 3.12.14):

| Watchlist | Tick(s) | Calls | Success | Failed | Throughput | Cache | Unavailable |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 5   | 1 | 5   | 5   | 0 | 1.66 qps  | 5   | 0 |
| 10  | 1 | 10  | 10  | 0 | 3.32 qps  | 10  | 0 |
| 25  | 1 | 25  | 25  | 0 | 8.33 qps  | 25  | 0 |
| 50  | 1 | 50  | 50  | 0 | 16.58 qps | 50  | 0 |

Every symbol is visited in **one** round (no first-batch cap). Throughput
is bounded by the synthetic latency, not the worker itself.

## 7. Telegram integration verification status

`MONITOR_APPRISE_URLS` is intentionally **not** populated in this
environment — no real Telegram bot token was configured.

What is verified by automated tests:

- The dispatcher never logs, returns, stores or surfaces a raw Apprise
  URL anywhere. Confirmed by `tests/unit/test_dispatcher.py`:
  - `test_destination_id_is_not_reversible`: the destination_id is
    `tgram:telegram:<sha256[:10]>` — irreversible and contains no part
    of the bot token.
  - `test_dispatcher_logs_redaction_no_token_in_logs`: the result's
    `target` field is the safe destination_id; the full token string
    never appears in logs or in any `NotificationResult`.
  - `test_dispatcher_init_exception_does_not_leak_url`: even when
    `apprise.Apprise.add()` raises with the bot token in the message,
    the dispatcher logs only `scheme://***` and never the raw URL.
  - `test_dispatcher_does_not_expose_url_in_result`: a runtime error
    from Apprise that echoes the token is sanitised in the
    `NotificationResult.error` field.
- The dashboard exposes `POST /api/notify-test` and `POST /api/notifications`
  which exercise the full dispatcher pipeline. With a configured
  `MONITOR_APPRISE_URLS=tgram://<token>/<chat_id>`, `notify-test` returns
  the per-destination success/error map with the safe id.
- `monitor-cli notify-test` and `monitor-worker --notify-test` cover the
  same path from the CLI side.
- `tests/unit/test_storage.py::test_alert_with_outbox_is_atomic`
  confirms the outbox stores only `destination_id` (never the URL) and
  the alert event + outbox rows commit together.
- `docs/TELEGRAM_SETUP.md` documents the exact BotFather workflow,
  `MONITOR_APPRISE_URLS` value, and `notify-test` verification path.

> Telegram delivery has **not** been verified against a real endpoint
> during this phase because doing so would require the user's bot
> token. The path is documented and unit-tested; the user completes
> verification by running `monitor-cli notify-test` with their own
> configured `MONITOR_APPRISE_URLS`.

**Exact-once delivery caveat:** the `docs/TELEGRAM_SETUP.md` document
explicitly states that exact-once Telegram delivery cannot be guaranteed
after an ambiguous network failure (Apprise returned success but the
worker did not persist `delivered_at`). The dispatcher retries up to
`MAX_NOTIFICATION_ATTEMPTS=5` and uses Telegram's `message_id`
deduplication where the bot token permits it.

## 8. Security review

### Code
- **No secret material is committed.** `.gitignore` excludes `.env`,
  `data/`, `logs/`; the committed `.env.example` contains no tokens.
- **All credentials live in environment variables.** No API keys,
  Telegram tokens, or Apprise URLs are hard-coded.
- **Apprise URL redaction is exhaustive.** Logs, outbox rows, API
  responses, `NotificationResult.target` and `NotificationResult.error`
  only carry the non-reversible `destination_id`. Verified by
  `test_dispatcher_logs_redaction_no_token_in_logs` and
  `test_dispatcher_does_not_expose_url_in_result`.
- **Auth is header-only.** `Authorization: Bearer <token>` is the only
  accepted authentication surface; `?token=…` query parameters are
  rejected (test `test_query_param_token_ignored`).
- **Non-loopback deployment without `MONITOR_API_TOKEN` returns 403**
  (test `test_non_loopback_without_token_is_rejected`).
- **XSS protection.** The dashboard's `app.js` builds every dynamic
  cell with `createElement` + `textContent`; a CI test asserts the
  string `.innerHTML` is **not** present anywhere in the static
  JavaScript bundle (`test_no_innerhtml_in_static`).
- **Input validation.** Pydantic models reject NaN/inf thresholds,
  unknown alert kinds/directions/modes, oversized strings, symbols
  containing `<>"'`;` characters; provider selection is validated
  against the registry.
- **Error message redaction.** `_safe_error_message()` regex-replaces
  values of `token=`, `secret=`, `password=`, `apikey=`, `api_key=`,
  scrubs any `scheme://...` URL down to `scheme://***`, and matches
  Telegram-shaped bot tokens (`\d{6,}:[A-Za-z0-9_\-]{20,}`).
- **Single-instance worker.** The SQLite `WorkerLock` (host + worker_id)
  plus an OS-level `flock` / `msvcrt.locking` prevent two workers from
  polling the same watchlist concurrently and producing duplicate
  alert events. The locks are only released *after* every thread has
  actually joined (`tests/unit/test_worker.py::test_lock_released_after_threads_join`).

### Repository
- `git log --all --full-history -- src/monitor/storage` confirms the
  Phase 1 storage files are now tracked.
- `git grep -iE 'telegram|bot.?token|BOT_TOKEN|MONITOR_APPRISE_URLS='`
  returns no committed secret.
- `git grep -E '(token|secret|password)=[^<>=]'` returns only test
  fixtures with placeholder strings.

## 9. Remaining limitations

1. **Telegram end-to-end delivery is unverified** — requires a real
   bot token; full instructions in §7 and `docs/TELEGRAM_SETUP.md`.
2. **CoinGecko `/market_chart` is aggressively rate-limited.** The
   worker handles this by backing off the affected provider. Users
   wanting minute-level crypto history should provide an Alpha Vantage
   key (the wiring exists; free tier supported but not enabled here).
3. **US market holidays** are not honoured by `is_us_market_open()`
   (Sup. item #5 explicitly accepts this approximation).
4. **Chart rendering is a basic inline SVG.** It is sufficient for
   reading price history but lacks zoom/pan/SMA overlays.
5. **No fundamentals, news, or candidate scoring** — explicitly out of
   scope for Phase 2B (Sup. rule: no advanced features until
   Supervisor approval).
6. **Multi-worker replication** (shared SQLite) is supported via the
   `WorkerLock` but not load-tested.
7. **Dashboard chart endpoint hits the provider directly** — the only
   provider call on the dashboard path. The cache is read everywhere
   else.

## 10. Instructions for launching the worker and dashboard

### Activation

```bash
conda activate amazon-research          # Python 3.12, all deps already installed
cp .env.example .env                    # optional
pip install -e .                        # editable install (no new env)
```

### Long-running worker

```bash
monitor-worker                          # polls every MONITOR_POLL_INTERVAL_SECONDS
# or
python -m monitor.worker
# or
monitor-cli worker
```

### Dashboard (separate terminal)

```bash
monitor-server
# open http://127.0.0.1:8765
```

### Both together

```bash
# PowerShell (Windows)
.\scripts\start.ps1

# Cross-platform
python scripts/start.py
# or
python scripts/start.py --worker-only
python scripts/start.py --server-only
python scripts/start.py --once           # worker: single round then exit
```

### Personal workflow

```bash
# 1. Add the demonstration watchlist (NVDA, AMD, MSFT, GOOGL, AVGO, TSM, BTC, ETH, SOL)
monitor-cli default-watchlist

# 2. Look up the current price
monitor-cli quote NVDA

# 3. Set a personal target price (notify_on_create is True by default)
monitor-cli alert NVDA personal-target price_above 175.00 --mode recurring
# or --no-notify-on-create if you only want future crossings

# 4. Verify Telegram wiring
export MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>"
monitor-cli notify-test
```

### Telegram setup

See `docs/TELEGRAM_SETUP.md` for the full step-by-step.

### Inspection

```bash
monitor-cli list                 # watchlist
monitor-cli alerts-list          # alert rules
monitor-cli schema-info          # schema version + tables
monitor-cli prune-observations   # delete price history > 7 days
```

---

**Status**: Phase 2B ready for Supervisor review. The branch is
`dev/phase-2b-core-validation`. It is **not** merged into `main`, not
published to PyPI, and no paid infrastructure was created.
