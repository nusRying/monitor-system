# Monitor System

A modular **stock, ETF and cryptocurrency** monitoring system with custom
alerts, Telegram / Discord / e-mail notifications and a self-hosted
FastAPI dashboard.

The architecture has two cooperating processes:

- **`monitor-worker`** — owns market data polling. Round-robin scheduler
  with per-provider rate limiting, durable notification outbox, and a
  SQLite-backed single-instance lock. Runs as a long-lived process and
  is the **only** process that talks to upstream providers.
- **`monitor-server`** (or `monitor-cli`) — fast HTTP dashboard / CLI
  that reads everything from SQLite (no provider calls on refresh).
  Watchlist / alert / portfolio management + an inline SVG price-history
  chart.

> Phase 2A reports live under `SUPERVISOR_REPORT_PHASE_2A.md`.
> Earlier Phase 1 report: `SUPERVISOR_REPORT.md`.

---

## Features

- US stocks, ETFs and cryptocurrencies on one watchlist.
- Live quotes and historical OHLCV charts.
- `price_above`, `price_below` and `percent_change` alerts with edge
  detection, re-arming on reset, one-time and recurring modes.
- Telegram / Discord / Slack / e-mail / push notifications via
  [Apprise](https://github.com/caronc/apprise) — durable outbox with
  bounded retries.
- Portfolio positions with **currency-aware** P&L (positions in
  different currencies are never silently combined).
- Lightweight technical indicators (SMA, EMA, RSI, volatility,
  % change).
- Honest `data_kind` labelling: `live`, `delayed`,
  `last_known_good`, `historical`, `unavailable`.
- Self-hosted, private FastAPI dashboard with bearer-token auth.

## Quick start

```bash
conda activate amazon-research          # Python 3.12, all deps already installed

cp .env.example .env                    # optional

pip install -e .                        # editable install (no new env)

# Long-running worker:
monitor-worker                          # polls watchlist + emits alerts

# Dashboard (separate terminal):
monitor-server                          # http://127.0.0.1:8765
```

CLI examples:

```bash
monitor-cli add AAPL --name "Apple"
monitor-cli add COIN:bitcoin --name "Bitcoin"
monitor-cli alert AAPL breakout price_above 200 --mode recurring
monitor-cli alerts-list
monitor-cli alert-disable 1
monitor-cli position AAPL 10 1500 --currency USD
monitor-cli quote AAPL
monitor-cli notify-test                 # exercises the Apprise wiring
```

## Configuration

All settings are read from environment variables (see `.env.example`).
The default providers need no credentials:

| Variable | Default | Notes |
| --- | --- | --- |
| `MONITOR_DATA_DIR` | `./data` | SQLite file lives here |
| `MONITOR_LOG_DIR`  | `./logs` | Rotating JSON log files |
| `MONITOR_TICK_INTERVAL_SECONDS` | `10` | Sleep between worker ticks |
| `MONITOR_DASHBOARD_HOST` | `127.0.0.1` | Bind address for the dashboard |
| `MONITOR_DASHBOARD_PORT` | `8765` | Dashboard port |
| `MONITOR_API_TOKEN` | _empty_ | Optional bearer token for non-loopback callers |
| `MONITOR_STOCK_PROVIDER` | `yahoo` | Provider for stocks/ETFs |
| `MONITOR_CRYPTO_PROVIDER` | `coingecko` | Provider for crypto |
| `MONITOR_APPRISE_URLS` | _empty_ | Comma-separated Apprise URLs (Telegram, Discord, …) |
| `MONITOR_ALERT_COOLDOWN_SECONDS` | `900` | Cooldown between identical alert notifications |

### Telegram

```bash
export MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>"
```

`monitor-cli notify-test` exercises the wiring without firing a real
alert.

## Tests

```bash
pytest                                  # all unit tests (offline + live)
pytest -m "not network"                 # offline only
pytest tests/unit/test_clean_import.py  # simulates a fresh Git checkout
```

Latest transcript: `docs/PHASE_2A_TEST_OUTPUT.txt` — **55 passed** in
~12 s.

## Security notes

- `.gitignore` excludes `.env`, `data/`, `logs/` and any `*.sqlite` in
  `src/monitor/storage/`. Credentials never reach the repository.
- Apprise URLs are reduced to `scheme://***` in every log line.
- Bearer-token auth only — query-parameter tokens are rejected.
- All dynamic dashboard cells are built with `textContent`; no
  `innerHTML` usage is permitted in `static/app.js`.

## License

MIT.
