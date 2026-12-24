# Monitor System

A modular **stock, ETF and cryptocurrency** monitoring system with custom
alerts, Telegram / Discord / e-mail notifications and a self-hosted
FastAPI dashboard.

> Phase 1 foundation — see [`SUPERVISOR_REPORT.md`](./SUPERVISOR_REPORT.md)
> for what is implemented, what is not, and what comes next.

---

## Features in this phase

- US stocks, ETFs and cryptocurrencies on one watchlist.
- Live quotes and historical OHLCV charts.
- `price_above`, `price_below` and `percent_change` alerts with cooldown.
- Telegram / Discord / Slack / e-mail / push notifications via
  [Apprise](https://github.com/caronc/apprise) — any channel Apprise
  supports, configured with one URL.
- Portfolio positions with unrealised P&L.
- Lightweight technical indicators (SMA, EMA, RSI, volatility, % change).
- Background polling engine that keeps running when the dashboard tab
  is closed (single-process daemon thread for now).
- Self-hosted, private FastAPI dashboard with token-optional auth.

## Quick start

```bash
# 1. Use the existing 'amazon-research' conda env (Python 3.12).
conda activate amazon-research

# 2. (optional) copy and edit the env file
cp .env.example .env

# 3. install the project in editable mode (no new env is created)
pip install -e .

# 4. launch the dashboard / monitor
monitor-server
# open http://127.0.0.1:8765
```

You can also drive the system from the CLI:

```bash
monitor-cli add AAPL --name "Apple" --note "long term"
monitor-cli quote AAPL
monitor-cli alert AAPL breakout price_above 200
monitor-cli position AAPL 10 1500 --note "starter position"
monitor-cli list
```

## Project layout

```
src/monitor/
  core/          # settings, logging, types, alert engine, monitor engine
  providers/     # market data abstraction + Yahoo Finance / CoinGecko
  storage/       # SQLAlchemy models + SQLite persistence
  analysis/      # technical indicators + portfolio valuation
  notifications/ # Apprise dispatcher
  dashboard/     # FastAPI app + static HTML/JS UI
  cli/           # monitor-server + monitor-cli entry points
tests/           # pytest suite (offline + live-network tests)
```

## Configuration

All settings are read from environment variables (see `.env.example`).
Credentials are *never* required for the default providers — both Yahoo
Finance and CoinGecko work with free public endpoints.

When you want Telegram notifications, set:

```env
MONITOR_APPRISE_URLS=tgram://<bot_token>/<chat_id>
```

(`<bot_token>` and `<chat_id>` must come from your own
[BotFather](https://t.me/BotFather) conversation — never commit them.)

## Tests

```bash
pytest                  # offline + live tests (auto-skip if no network)
pytest -m "not network" # offline-only
```

## Security notes

- API keys and Telegram tokens are loaded from environment variables only.
- `.gitignore` excludes `.env`, `data/` and `logs/`.
- No automatic orders are placed — this is monitoring + analytics only.

## Related services

[Equibles](https://equibles.com): stock market data API

## License

MIT.
