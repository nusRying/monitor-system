<div align="center">

<img src="media/banner.jpg" alt="Sentinel" width="100%">

### Know when it matters. Ignore the rest.

Sentinel watches your stocks, ETFs and crypto, tells you when something needs you,
and shows how your portfolio is really doing.

[Watch the film](https://cdn.jsdelivr.net/gh/nusRying/monitor-system@dff9b92/media/sentinel-intro.mp4) ·
[What it does](#what-it-does) ·
[For advisers](#for-financial-advisers) ·
[Run the open engine](#run-the-open-engine)

<a href="https://cdn.jsdelivr.net/gh/nusRying/monitor-system@dff9b92/media/sentinel-intro.mp4"><img src="media/sentinel-intro.gif" alt="Scenes from the Sentinel intro film: checking a phone all day, then one alert when it matters" width="800"></a>

<sub>▶ Click for the full film with sound (46 seconds)</sub>

</div>

---

## The problem

You check the price at breakfast, at work and at dinner. Most of the time nothing
has happened. The one time it does, you are looking the other way.

Sentinel does the watching. You say what matters, and it reaches you by
Telegram, Discord, Slack, email or a notification on your phone or computer.

## What it does

### Alerts that are worth reading

Price, percent change, one-year highs and lows, moving averages, RSI, volume, a
fall from the high, your own cost, results and dividends. Before you save an
alert, Sentinel shows **how often it would have fired in the past year**.

<img src="media/alerts.jpg" alt="The alerts page with a new alert form and four alerts" width="100%">

### Your true return, next to the S&P 500

Counted from your trades, with splits, dividends, fees and exchange rates, and
what the same money would have made in the index.

<img src="media/performance.jpg" alt="Portfolio performance compared with the S&P 500" width="100%">

### See the danger before it arrives

What one bad day costs, what your holdings would have done in past crises, and
which of them causes the swings.

<img src="media/risk.jpg" alt="Portfolio risk: swings, past crises and sectors" width="100%">

### Ask about your own money

The assistant answers from your holdings, notes and alerts and from market data,
numbers its sources, and marks figures it could not find in them. It is off until
you turn it on.

<img src="media/assistant.jpg" alt="The assistant answering what needs attention today, with numbered sources" width="100%">

### The market at a glance

<table>
<tr>
<td width="50%"><img src="media/discover.jpg" alt="Map of the biggest US companies by size and change"><br><b>Discover</b><br>A market map, company search, side-by-side comparison, and what well-known investors bought and sold.</td>
<td width="50%"><img src="media/calendar.jpg" alt="Calendar with results, dividends and interest rate decisions"><br><b>Calendar</b><br>Results, dividends and rate decisions for what you follow.</td>
</tr>
<tr>
<td width="50%"><img src="media/market.jpg" alt="Market indicators sorted into good signs and cautions"><br><b>Market</b><br>Is the market cheap, stretched, fearful or calm? Each sign with its rule of thumb.</td>
<td width="50%"><img src="media/watchlist.jpg" alt="Watchlist with prices and small charts"><br><b>Watchlist</b><br>Prices with an honest label: live, delayed or last known.</td>
</tr>
</table>

<sub>All pictures show an example portfolio.</sub>

## For financial advisers

- **One portfolio for each client**, with an overview of all of them.
- **Client reports** to print or save as a PDF, with your own name, logo and
  choice of sections, for any quarter, year or dates.
- **A journal** for each client, and one list of every follow-up that is due.
- **The figures advisers use:** Sharpe, Sortino, Treynor, alpha, capture ratios,
  value at risk, rebalancing and factor tilts.
- **Planning tools** for retirement, education, loans, bonds, insurance and taxes.

## Built as a service

| | |
| --- | --- |
| **Accounts** | Every customer has a private workspace |
| **Sign-in** | Hashed passwords, two-step sign-in with recovery codes |
| **Secrets** | Alert channels are stored encrypted |
| **Your data** | Export it or delete your account yourself |
| **Plans** | Free and Pro limits, and customer management for the operator |
| **Delivery** | Alerts wait in a queue and are tried again if sending fails |
| **Runs on** | Python, FastAPI, SQLite or Postgres, Docker with HTTPS |

It also installs as an app on a phone or computer.

## Status

Sentinel is in private development and **not open for sign-up yet**. To hear when
it opens, choose **Watch** on this repository.

This repository holds the **open engine Sentinel started from**: watchlist,
quotes, alerts, notifications and a simple dashboard. The service shown above is
developed separately, and its code is not in here.

## Run the open engine

Python 3.10 or newer. No API key needed: prices come from Yahoo Finance and
CoinGecko.

```bash
git clone https://github.com/nusRying/monitor-system.git
cd monitor-system
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
monitor-worker                   # fetches prices and sends alerts
```

In a second terminal, with the same environment active:

```bash
monitor-server                   # http://127.0.0.1:8765
```

Or from the command line:

```bash
monitor-cli add AAPL --name "Apple"
monitor-cli quote AAPL
monitor-cli alert AAPL breakout price_above 200
monitor-cli list
```

For notifications, copy `.env.example` to `.env` and give any
[Apprise](https://github.com/caronc/apprise) address, for example Telegram:

```env
MONITOR_APPRISE_URLS=tgram://<bot_token>/<chat_id>
```

<details>
<summary>How the code is laid out</summary>

```
src/monitor/
  core/           settings, logging, types, alert engine
  providers/      Yahoo Finance and CoinGecko behind one interface
  storage/        SQLAlchemy models on SQLite
  analysis/       indicators and portfolio valuation
  notifications/  Apprise dispatcher
  dashboard/      FastAPI app and the web page
  worker.py       monitor-worker: polls prices and sends alerts
  cli/            monitor-server and monitor-cli
tests/            pytest suite
```

Tests: `pip install -e ".[dev]"`, then `pytest -m "not network"`.
More in the [phase reports](docs/reports).

</details>

## Good to know

Sentinel gives information, not investment advice, and never places orders.
Prices can be late or wrong, so check what matters before you act on it.

## Related services

[Equibles](https://equibles.com): stock market data API

## License

The code in this repository is MIT. The Sentinel name, logo, pictures and film
are not included in that licence.
