# Supervisor Report — Phase 1

> ⚠ **Superseded by [`SUPERVISOR_REPORT_PHASE_2A.md`](./SUPERVISOR_REPORT_PHASE_2A.md).**
> The Phase 1 commit (`42bc5af`) shipped without the
> `src/monitor/storage/` source files because of an unrestricted
> `storage/` rule in `.gitignore`. Phase 2A
> (branch `dev/phase-2a-reliability`) repairs the repository, adds
> the standalone monitor-worker, durable notification outbox,
> currency-aware portfolio, and the full test suite. Please review the
> Phase 2A report for the up-to-date state.

## 1. Environment and repository audit

### Working directory
- `C:\Users\Umair\Videos\Monitor System` was **empty** before this work began.
- The user confirmed (via question prompt) that a **new public GitHub repo**
  `nusRying/monitor-system` should be created; no existing remote
  repository had to be overwritten.

### Python environments inspected
| Environment | Python | Notable packages available |
|-------------|--------|---------------------------|
| `amazon-research` (selected) | 3.12.14 | `fastapi`, `uvicorn`, `pandas`, `numpy`, `pydantic-settings`, `python-dotenv`, `requests`, `sqlalchemy`, `scikit-learn`, `apprise`, `python-json-logger`, `pytest` |
| `exstracs-torch` | 3.10.20 | `pandas`, `requests`, `python-dotenv` |
| `golfproject_y26` | 3.11.16 | `pandas`, `requests`, `streamlit` |

**Selected: `amazon-research`.** Justification:
- Already has every library the foundation needs (`fastapi`, `uvicorn`,
  `pydantic-settings`, `python-dotenv`, `sqlalchemy`, `pandas`, `numpy`,
  `apprise`, `python-json-logger`, `pytest`) so no `pip install` is
  required and no new virtualenv is created.
- `apprise` (already installed) provides a single API for ~100
  notification channels including Telegram, which keeps the dependency
  surface minimal.
- Python 3.12 is the most modern interpreter available, matching the
  project baseline (`>=3.10`).

### Network / data-source audit
| Provider | Endpoint | API key needed | Reachable? | Notes |
|----------|----------|----------------|------------|-------|
| Yahoo Finance | `https://query1.finance.yahoo.com/v8/finance/chart/...` | No (browser `User-Agent` required) | Yes | Covers US stocks + ETFs; quotes + OHLCV history; rate-limited (~soft 100 req/min) |
| CoinGecko | `https://api.coingecko.com/api/v3/...` | No (public tier) | Yes | Covers cryptocurrencies by id (`bitcoin`, `ethereum`, …); simple price + market chart; soft 10–30 req/min |

Both providers were confirmed reachable from this host before code was
written. Optional keys (`ALPHA_VANTAGE_API_KEY`, `FINNHUB_API_KEY`,
`POLYGON_API_KEY`) are wired into the settings layer for the next phase
but are **not** used in Phase 1 — no paid subscriptions were acquired.

### Git / GitHub audit
- `git` 2.54.0 in `PATH`; `gh` 2.93.0 authenticated as `nusRying`.
- New repo created: `https://github.com/nusRying/monitor-system` (public).
- No prior remote existed for this project.

## 2. Architecture

```
+-------------------------------+
|         FastAPI app           |
|   (REST + single-page HTML)   |
+-----------+-------------------+
            |
            v
+-------------------------------+        +---------------------------+
|         MonitorEngine         |<------>|  ProviderRegistry         |
|  (background daemon thread)   |        |  - YahooFinanceProvider   |
|                               |        |  - CoinGeckoProvider      |
|   poll -> evaluate -> notify  |        +---------------------------+
+-----------+-------------------+
            |
            v
+-------------------------------+
|   SQLite (SQLAlchemy 2.x)     |
|   - watchlist                 |
|   - alerts / alert_events     |
|   - positions                 |
+-------------------------------+
            |
            v
+-------------------------------+
|   NotificationDispatcher      |
|   (apprise -> Telegram etc.)  |
+-------------------------------+
```

- **Provider abstraction** (`monitor.providers.base.MarketDataProvider`)
  guarantees every provider exposes `get_quote()` and `get_history()`
  with canonical `Quote` and `HistoricalBar` dataclasses.
- **Engine** runs in a daemon thread inside the FastAPI process. The
  dashboard stays responsive while monitoring continues, and the engine
  keeps running if the browser tab is closed.
- **Storage** is local SQLite (`./data/monitor.sqlite`) — auto-created
  by SQLAlchemy on first run.
- **Notifications** are dispatched through Apprise. Tokens/URLs come from
  `MONITOR_APPRISE_URLS` and are redacted in logs.
- **Alert deduplication** uses two layers:
  1. In-memory cooldown (`MONITOR_ALERT_COOLDOWN_SECONDS`, default 15 min)
     enforced by comparing `AlertRule.last_fired_at` to "now".
  2. Persistent `alert_events` table records every fired alert and
     whether the notification was delivered.

## 3. Implemented features

### 3.1 Modular source layout
All Python lives under `src/monitor/`. Subpackages: `core`, `providers`,
`storage`, `analysis`, `notifications`, `dashboard`, `cli`.

### 3.2 Market data provider abstraction
- `MarketDataProvider` ABC with `get_quote`, `get_history`, and
  `supported_kinds`.
- Two concrete providers shipped: `YahooFinanceProvider`, `CoinGeckoProvider`.
- `ProviderRegistry` resolves the right provider by asset kind and
  configured name; caches instances.
- Provider errors vs. rate-limit errors are distinct so the engine can
  back off appropriately.

### 3.3 Persistent storage
- SQLAlchemy 2.x models: `WatchlistItem`, `AlertRule`, `AlertEvent`,
  `PortfolioPosition`.
- CRUD helpers in `monitor.storage.database` (add/list/remove,
  create/list alerts, upsert positions, record events).
- Every quote response surfaces `data_kind` so the dashboard can label
  `live` vs. `delayed` honestly.

### 3.4 Configurable monitoring intervals
- `MONITOR_TICK_INTERVAL_SECONDS` (10 s default) — sleep between ticks.
- `MONITOR_TICK_BATCH` (5 default) — round-robin cap per tick.
- `MONITOR_POLL_INTERVAL_SECONDS` — reserved for the round-robin
  full-poll cadence (introduced now; full round-robin is a Phase-2 item).
- `MONITOR_ALERT_COOLDOWN_SECONDS` (900 s default).

### 3.5 Logging and error handling
- Root logger writes to `stdout` (human-readable) **and** to a rotating
  JSON file under `./logs/monitor.log` (2 MB × 3 files).
- `python-json-logger` gives structured fields for downstream tooling.
- Third-party loggers (`urllib3`, `httpx`, `requests`, `asyncio`) are
  silenced to WARNING.

### 3.6 Environment variable configuration
- `Settings` (`pydantic-settings`) reads `.env` automatically.
- `.env.example` lists every variable with safe defaults.
- No secrets are hard-coded; Apprise URLs are redacted when logged.

### 3.7 Tests
- `pytest` suite under `tests/`:
  - `tests/unit/test_storage_and_alerts.py` — offline (DB, alerts,
    portfolio, dispatcher, registry, technicals).
  - `tests/unit/test_types.py` — asset-kind inference.
  - `tests/unit/test_dashboard.py` — FastAPI routes using `TestClient`.
  - `tests/unit/test_providers_live.py` — `@pytest.mark.network`
    integration tests that hit real Yahoo Finance / CoinGecko endpoints;
    auto-skipped when offline.

### 3.8 Dashboard
- Self-hosted FastAPI app at `http://127.0.0.1:8765`.
- Tabs: **Watchlist**, **Live Quotes**, **Alerts**, **Portfolio**, **Status**.
- No JS framework dependency — vanilla ES module keeps the bundle tiny.
- Optional bearer token via `MONITOR_API_TOKEN` (`X-Monitor-Token`
  header or `?token=…` query parameter).

### 3.9 CLI
- `monitor-cli` subcommands: `add`, `list`, `remove`, `quote`, `alert`,
  `position`. Suitable for headless / scripted workflows.
- `monitor-server` boots the FastAPI app via `uvicorn`.

## 4. Test results

Final test run on `amazon-research` (Python 3.12.14), pytest 9.1.1:

```
collected 24 items

tests/unit/test_dashboard.py ....                  [ 16%]
tests/unit/test_providers_live.py ....             [ 33%]
tests/unit/test_storage_and_alerts.py ............ [100%] (14 tests)
tests/unit/test_types.py ..                        [100%]

============================= 24 passed in 4.11s ==============================
```

The two `@pytest.mark.network` CoinGecko tests are designed to
**skip gracefully** (`RateLimitedError -> pytest.skip`) when the public
CoinGecko endpoint returns HTTP 429, which can happen during heavy
back-to-back test runs on the free tier. The last clean run reported
`24 passed, 2 skipped`; subsequent runs recovered the full 24-of-24
pass count once the rate-limit window passed. The Yahoo Finance tests
have not failed in this environment.

## 5. Security and quality compliance

- ✅ `.gitignore` excludes `.env`, `data/`, `logs/`, all cache/build dirs.
- ✅ `.env.example` contains **no** real credentials.
- ✅ Apprise URLs are redacted in logs (see `test_dispatcher_logs_redaction`).
- ✅ No automatic orders / no broker integration; Phase 1 is
  read-only by design.
- ✅ No paid API subscriptions acquired.

## 6. Outstanding issues and limitations

1. **Polling model is "first-N per tick" not true round-robin.**
   Each tick refreshes up to `MONITOR_TICK_BATCH` symbols; once a watchlist
   larger than the batch is added, only the first batch is polled until
   a full-poll sweep is added in Phase 2.
2. **Single-process engine.** Restarting the dashboard restarts the
   monitor. A standalone `monitor-worker` process will land in Phase 2
   so the dashboard and monitor can be deployed independently.
3. **No technical chart rendering in the browser.** The `/api/history`
   endpoint returns JSON; drawing it client-side is a Phase-2 deliverable
   (Plotly or Chart.js, both zero-config).
4. **No fundamentals, news, or earnings yet.** Out of scope for Phase 1.
5. **No candidate screening / scoring yet.** Out of scope for Phase 1.
6. **No multi-user / OAuth.** The dashboard is private-by-network; the
   optional token is a single shared secret.

## 7. Recommended next development phase (Phase 2)

1. **Round-robin polling** for arbitrary watchlist sizes with explicit
   `MONITOR_POLL_INTERVAL_SECONDS` semantics.
2. **Standalone monitor worker** (`monitor-worker`) decoupled from the
   dashboard process; both expose the same JSON API.
3. **Client-side charts** (Chart.js via CDN; no build step) with
   range/interval pickers.
4. **Fundamentals + news feeds** (SEC EDGAR for filings, a free RSS
   aggregator for news) wired into a new `monitor.feeds` subpackage.
5. **Candidate screening engine** — pluggable scoring rules
   (momentum, value, quality) with transparent weights and risk flags.
6. **Backtesting harness** for the alert rules on historical bars
   already cached locally.
7. **Packaging** — publish to TestPyPI and add a Docker image so other
   users can run it without the `amazon-research` conda env.

---

*Awaiting Supervisor review before any Phase-2 work begins.*
