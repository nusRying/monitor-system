"""Investment opportunity scanner.

This module orchestrates one full research pass per symbol:

1. Resolve symbol -> asset type (stock / etf / crypto).
2. Resolve symbol -> CIK (equities only; ETFs use Yahoo only; crypto uses
   CoinGecko + Yahoo).
3. Fetch historical price history (Yahoo daily for equities/ETFs/crypto;
   CoinGecko free caps at 365 days so we use Yahoo as the primary
   historical source for all asset classes).
4. Fetch fundamentals:
   - stocks: SEC EDGAR companyfacts API + Yahoo ratios
   - ETFs: Yahoo ratios only (no AUM/expense from SEC)
   - crypto: CoinGecko /coins/{id} + Yahoo history
5. Compute technical indicators on the cached history (>= 250 daily
   bars for equities, >= 90 daily bars for crypto to allow meaningful
   SMA-style metrics).
6. Build scoring inputs from these sources.
7. Compute the score, decide ``is_actionable``.
8. Persist the snapshot via ``monitor.storage.database.record_research_snapshot``.
9. Return truthful status (success / skipped with reason).

Same code path is used by the dashboard ``/api/research/scan`` and by
the persistent research scheduler.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd

from monitor.core.logging import get_logger
from monitor.research.models.scoring import (
    CRYPTO_MANDATORY,
    CRYPTO_MODEL_VERSION,
    CRYPTO_WEIGHTS,
    CryptoInputs,
    EQUITY_MANDATORY,
    EQUITY_MODEL_VERSION,
    ETF_MANDATORY,
    ETF_MODEL_VERSION,
    EquityInputs,
    EtfInputs,
    FundamentalObservation,
    ResearchScore,
    score_crypto,
    score_equity,
    score_etf,
)
from monitor.research.providers import sec_edgar as se
from monitor.research.providers.sec_edgar import (
    DEFAULT_USER_AGENT,
    ForeignIssuerError,
    SecEdgarError,
    SecEdgarRateLimited,
    compute_debt_to_equity,
    compute_fcf,
    compute_gross_margin,
    compute_operating_margin,
    compute_roe,
    compute_yoy,
    fetch_all_metrics,
    fetch_metric,
    latest_period,
    prior_year_period,
    reset_ticker_table_cache,
    resolve_cik,
)
from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot, fetch_ratio_snapshot
from monitor.research.technical.indicators import IndicatorSet, compute_indicators
from monitor.storage import database as db

LOG = get_logger(__name__)


# ---------------------------------------------------------------------------
# Default universes. Phase 3B lists these as the starting set;
# they are configurable in code and overridable by the scheduler.
# ---------------------------------------------------------------------------

DEFAULT_EQUITY_UNIVERSE: List[str] = [
    # Mega-cap / large-cap US technology
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NFLX",
    # Semiconductors
    "NVDA", "AMD", "AVGO", "TSM", "QCOM", "TXN", "INTC", "MU",
    # Established large-cap
    "JPM", "BAC", "WFC", "XOM", "CVX", "JNJ", "PG", "KO", "PEP", "MCD",
    # Growth
    "SHOP", "SNOW", "DDOG", "NET", "CRWD", "PANW", "ZS",
    # Established profitable
    "MSFT", "AAPL", "V", "MA", "ADBE", "AVGO", "COST", "HD", "LOW",
    # Healthcare
    "UNH", "LLY", "PFE", "ABBV", "MRK", "TMO", "ABT",
    # Consumer
    "NKE", "SBUX", "TGT", "WMT",
    # Industrial / Energy
    "CAT", "DE", "BA", "GE", "LIN",
    # Communications / media
    "DIS", "NFLX", "T",
    # Crypto-adjacent
    "COIN", "MSTR",
]
# Dedup while preserving order
DEFAULT_EQUITY_UNIVERSE = list(dict.fromkeys(DEFAULT_EQUITY_UNIVERSE))

DEFAULT_ETF_UNIVERSE: List[str] = [
    # Broad-market
    "SPY", "QQQ", "VOO", "VTI", "DIA", "IWM", "SCHB",
    # Sector
    "XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU",
    # Thematic / growth
    "VGT", "SOXX", "SMH", "IBB", "KOMP",
    # Income / bond
    "AGG", "BND", "TLT", "HYG", "LQD",
]
DEFAULT_ETF_UNIVERSE = list(dict.fromkeys(DEFAULT_ETF_UNIVERSE))

DEFAULT_CRYPTO_UNIVERSE: List[str] = [
    "COIN:bitcoin", "COIN:ethereum", "COIN:solana", "COIN:binancecoin",
    "COIN:cardano", "COIN:polkadot", "COIN:solana", "COIN:chainlink",
    "COIN:avalanche-2", "COIN:polygon", "COIN:uniswap", "COIN:litecoin",
    "COIN:stellar", "COIN:cosmos", "COIN:monero", "COIN:tron",
    "COIN:filecoin", "COIN:near", "COIN:aptos", "COIN:sui",
    "COIN:arbitrum", "COIN:optimism", "COIN:aptos", "COIN:hedera-hashgraph",
    "COIN:maker", "COIN:render-token", "COIN:the-graph",
    "COIN:fantom", "COIN:sei-network", "COIN:injective-protocol",
    "COIN:celo", "COIN:kava", "COIN:threshold",
]
DEFAULT_CRYPTO_UNIVERSE = list(dict.fromkeys(DEFAULT_CRYPTO_UNIVERSE))


# Yahoo symbol normalisation. We expose ``yahoo_symbol_for`` so a single
# canonical translation happens here, not in every caller.
#
# Phase 3B invariant: Yahoo's chart endpoint requires the ``BTC-USD``
# style for cryptocurrencies.  We map the canonical ticker (``BTC``,
# ``ETH``) to the Yahoo ``XXX-USD`` form so the scanner can actually
# pull a real price history.  CoinGecko uses the canonical ticker
# (``BTC``) directly, which is what ``coingecko_id_for`` produces.
_COIN_TO_YAHOO = {
    "BITCOIN": "BTC-USD",
    "ETHEREUM": "ETH-USD",
    "SOLANA": "SOL-USD",
    "BINANCECOIN": "BNB-USD",
    "CARDANO": "ADA-USD",
    "POLKADOT": "DOT-USD",
    "CHAINLINK": "LINK-USD",
    "AVALANCHE-2": "AVAX-USD",
    "POLYGON": "MATIC-USD",
    "UNISWAP": "UNI-USD",
    "LITECOIN": "LTC-USD",
    "STELLAR": "XLM-USD",
    "COSMOS": "ATOM-USD",
    "MONERO": "XMR-USD",
    "TRON": "TRX-USD",
    "FILECOIN": "FIL-USD",
    "NEAR": "NEAR-USD",
    "APTOS": "APT-USD",
    "SUI": "SUI-USD",
    "ARBITRUM": "ARB-USD",
    "OPTIMISM": "OP-USD",
    "HEDERA-HASHGRAPH": "HBAR-USD",
    "MAKER": "MKR-USD",
    "RENDER-TOKEN": "RNDR-USD",
    "THE-GRAPH": "GRT-USD",
    "FANTOM": "FTM-USD",
    "SEI-NETWORK": "SEI-USD",
    "INJECTIVE-PROTOCOL": "INJ-USD",
    "CELO": "CELO-USD",
    "KAVA": "KAVA-USD",
    "THRESHOLD": "T-USD",
}


def yahoo_symbol_for(symbol: str, asset_kind: str) -> str:
    """Convert a project symbol to Yahoo's chart-endpoint format.

    Crypto symbols (e.g. ``COIN:bitcoin`` or ``BTC``) are translated to
    the ``BTC-USD`` style so the Yahoo chart endpoint returns a real
    history.  Anything not in the static map falls back to the
    uppercase canonical ticker.
    """
    raw = symbol.strip().upper()
    if asset_kind == "crypto":
        if raw.startswith("COIN:"):
            key = raw.split(":", 1)[1].replace("-", "-")
            mapped = _COIN_TO_YAHOO.get(key)
            if mapped is not None:
                return mapped
            return key  # last resort: ticker-shaped string
        # ``BTC`` -> ``BTC-USD`` etc.
        mapped = _COIN_TO_YAHOO.get(raw)
        if mapped is not None:
            return mapped
        # Common pattern: append ``-USD`` so Yahoo has *some* chance.
        if "-" not in raw:
            return f"{raw}-USD"
        return raw
    return raw


def coingecko_id_for(symbol: str) -> str:
    raw = symbol.strip().upper()
    if raw.startswith("COIN:"):
        return raw.split(":", 1)[1].lower()
    return raw.lower()


# ---------------------------------------------------------------------------
# Price-history helpers.
# ---------------------------------------------------------------------------

YAHOO_HISTORY_MAX_RANGE = {
    # Use ranges long enough for SMA200 + 1y return + 2y comp on
    # equities and ETFs. Yahoo Finance's chart endpoint supports up to
    # ``max`` for these tickers; we use 5y for major US equities and
    # 2y for everything else (cryptos are limited to 730 days by Yahoo).
    "equity_5y": "5y",
    "equity_2y": "2y",
    "etf_5y": "5y",
    "etf_2y": "2y",
    "crypto_max": "max",
}


def fetch_yahoo_history(
    symbol: str,
    *,
    asset_kind: str,
    interval: str = "1d",
    range_override: Optional[str] = None,
    timeout: float = 20.0,
) -> pd.DataFrame:
    """Fetch Yahoo daily history for a symbol.

    Crypto symbols must be passed in Yahoo format (``BTC-USD``) or
    returned empty. We do not fabricate values for missing bars; we
    return whatever Yahoo provides.
    """
    import requests as _requests

    raw = yahoo_symbol_for(symbol, asset_kind)
    if asset_kind == "crypto":
        # Yahoo requires ``BTC-USD`` style for crypto.
        if "-" not in raw:
            return pd.DataFrame()
    if range_override:
        range_ = range_override
    else:
        range_ = (
            YAHOO_HISTORY_MAX_RANGE["crypto_max"]
            if asset_kind == "crypto"
            else (YAHOO_HISTORY_MAX_RANGE["equity_5y"] if asset_kind == "stock" else YAHOO_HISTORY_MAX_RANGE["etf_5y"])
        )
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{raw}"
    params = {"range": range_, "interval": interval, "events": "div,split"}
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    try:
        resp = _requests.get(url, params=params, headers=headers, timeout=timeout)
    except _requests.RequestException as exc:
        LOG.warning("yahoo.history.network symbol=%s err=%s", symbol, exc)
        return pd.DataFrame()
    if resp.status_code != 200:
        LOG.warning("yahoo.history.http symbol=%s status=%s", symbol, resp.status_code)
        return pd.DataFrame()
    try:
        payload = resp.json()
    except ValueError:
        return pd.DataFrame()
    res = payload.get("chart", {}).get("result") or []
    if not res:
        return pd.DataFrame()
    r0 = res[0]
    ts = r0.get("timestamp") or []
    indicators = r0.get("indicators", {}) or {}
    quote = (indicators.get("quote") or [{}])[0]
    adjclose = (indicators.get("adjclose") or [{}])[0].get("adjclose") or []
    if not ts:
        return pd.DataFrame()
    closes = quote.get("close") or adjclose
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    volumes = quote.get("volume") or []
    if not closes:
        closes = adjclose
    df = pd.DataFrame(
        {
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": volumes,
        },
        index=pd.to_datetime(ts, unit="s", utc=True).tz_convert(None),
    )
    df = df.dropna(subset=["close"]).astype(float)
    return df


# ---------------------------------------------------------------------------
# Fundamentals aggregation.
# ---------------------------------------------------------------------------


@dataclass
class EquityFundamentalsBundle:
    inputs: EquityInputs
    observations: List[FundamentalObservation]
    has_sufficient_history: bool
    latest_period_end: Optional[datetime]
    metrics_as_of: Optional[datetime]


def fetch_equity_fundamentals(
    ticker: str,
    *,
    yahoo_history: Optional[pd.DataFrame] = None,
    user_agent: str = DEFAULT_USER_AGENT,
    as_of: Optional[datetime] = None,
) -> EquityFundamentalsBundle:
    """Fetch SEC companyfacts + Yahoo ratios, build EquityInputs.

    Handles missing data explicitly: missing ratios / metrics surface
    as ``None``. Recent YoY comparison requires both current and prior
    period with matching unit / scale.

    Phase 4A: ``as_of`` is a back-test cutoff.  When provided we
    forward it to :func:`sec_edgar.fetch_all_metrics` so only
    observations filed on or before ``as_of`` are eligible, and to
    :func:`sec_edgar.latest_observation` so per-metric selection
    honours the same window.  Real production scans omit it; the
    backtesting engine always passes it.
    """
    observations: List[FundamentalObservation] = []
    inputs = EquityInputs()
    latest_period_end: Optional[datetime] = None
    metrics_as_of: Optional[datetime] = None

    cik = resolve_cik(ticker, user_agent=user_agent)
    if not cik:
        LOG.debug("equity.fundamentals.no_cik ticker=%s", ticker)
    else:
        try:
            facts = fetch_all_metrics(cik, user_agent=user_agent, as_of=as_of)
        except (SecEdgarError, SecEdgarRateLimited) as exc:
            LOG.warning("equity.fundamentals.sec_failed ticker=%s err=%s", ticker, exc)
            facts = {}

        concept_map = {
            "revenue": "Revenues",
            "net_income": "NetIncomeLoss",
            "operating_income": "OperatingIncomeLoss",
            "gross_profit": "GrossProfit",
            "stockholders_equity": "StockholdersEquity",
            "total_assets": "Assets",
            "total_liabilities": "Liabilities",
            "long_term_debt": "LongTermDebtNoncurrent",
            "operating_cash_flow": "NetCashProvidedByUsedInOperatingActivities",
            "capital_expenditures": "PaymentsToAcquirePropertyPlantAndEquipment",
            "shares_outstanding": "CommonStockSharesOutstanding",
        }
        for key, concept in concept_map.items():
            rows = facts.get(concept, [])
            if not rows:
                continue
            # Phase 4A: use an explicit helper, not ``rows[-1]``; the
            # underlying list is sorted descending so ``[-1]`` is the
            # OLDEST observation.
            latest = se.latest_observation(rows, as_of=as_of)
            if latest is None:
                continue
            inputs_attr_map = {
                "revenue": "revenue",
                "net_income": "net_income",
                "operating_income": "operating_income",
                "gross_profit": "gross_profit",
                "stockholders_equity": "stockholders_equity",
                "total_assets": "total_assets",
                "total_liabilities": "total_liabilities",
                "long_term_debt": "long_term_debt",
                "operating_cash_flow": "operating_cash_flow",
                "capital_expenditures": "capital_expenditures",
            }
            target = inputs_attr_map.get(key)
            if not target:
                continue
            # Store raw inputs as a record of what we saw
            setattr(inputs, target, latest.value)
            observations.append(
                FundamentalObservation(
                    metric=concept,
                    value=latest.value,
                    unit=latest.unit,
                    scale=latest.scale,
                    period_end=latest.period_end,
                    period_type=latest.period_type,
                    fiscal_year=latest.fiscal_year,
                    fiscal_period=latest.fiscal_period,
                    frame=latest.frame,
                    accession=latest.accession,
                    filed_at=latest.filed_at,
                    source_url=latest.source_url,
                )
            )
            if latest_period_end is None or latest.period_end > latest_period_end:
                latest_period_end = latest.period_end
            if metrics_as_of is None or latest.filed_at > metrics_as_of:
                metrics_as_of = latest.filed_at

        # YoY for income / revenue / FCF.
        def _yoy(metric_name: str, attr_name: str) -> None:
            rows = facts.get(metric_name, [])
            if not rows:
                return
            latest = se.latest_observation(rows, as_of=as_of)
            if latest is None:
                return
            prior = se.prior_year_observation(latest, rows, as_of=as_of)
            if prior is None:
                return
            yoy = compute_yoy(latest, prior)
            if yoy is not None:
                setattr(inputs, attr_name, yoy)

        _yoy("Revenues", "revenue_yoy")
        _yoy("NetIncomeLoss", "earnings_yoy")
        # FCF YoY requires FCF in current + prior year at matching units.
        rev_now = facts.get("NetCashProvidedByUsedInOperatingActivities", [])
        capex_now = facts.get("PaymentsToAcquirePropertyPlantAndEquipment", [])
        # Need to find matching prior period: pair current + prior by
        # period_end & period_type.
        if rev_now and capex_now:
            latest_rev = se.latest_observation(rev_now, as_of=as_of)
            prior_rev = (
                se.prior_year_observation(latest_rev, rev_now, as_of=as_of)
                if latest_rev is not None
                else None
            )
            latest_capex = None
            if latest_rev is not None:
                for cand in sorted(capex_now, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == latest_rev.period_end and cand.unit == latest_rev.unit:
                        latest_capex = cand
                        break
            if prior_rev:
                for cand in sorted(capex_now, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == prior_rev.period_end and cand.unit == prior_rev.unit:
                        prior_capex = cand
                        break
            else:
                prior_capex = None
            if latest_capex and prior_capex:
                cur_fcf = compute_fcf(latest_rev, latest_capex)
                prior_fcf = compute_fcf(prior_rev, prior_capex)
                if cur_fcf is not None and prior_fcf is not None and prior_fcf != 0:
                    inputs.fcf_yoy = (cur_fcf - prior_fcf) / abs(prior_fcf)

        # Margins & ROE require both numerator and denominator at the
        # same period_end with matching unit/scale.
        rev = facts.get("Revenues", [])
        gp = facts.get("GrossProfit", [])
        opi = facts.get("OperatingIncomeLoss", [])
        ni = facts.get("NetIncomeLoss", [])
        eq = facts.get("StockholdersEquity", [])

        if rev and gp:
            latest_rev = se.latest_observation(rev, as_of=as_of)
            latest_gp = None
            if latest_rev is not None:
                for cand in sorted(gp, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == latest_rev.period_end and cand.unit == latest_rev.unit and cand.scale == latest_rev.scale:
                        latest_gp = cand
                        break
            if latest_gp:
                gm = compute_gross_margin(latest_gp, latest_rev)
                if gm is not None:
                    inputs.gross_margin = gm

        if rev and opi:
            latest_rev = se.latest_observation(rev, as_of=as_of)
            latest_opi = None
            if latest_rev is not None:
                for cand in sorted(opi, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == latest_rev.period_end and cand.unit == latest_rev.unit and cand.scale == latest_rev.scale:
                        latest_opi = cand
                        break
            if latest_opi:
                om = compute_operating_margin(latest_opi, latest_rev)
                if om is not None:
                    inputs.operating_margin = om

        if ni and eq:
            latest_ni = se.latest_observation(ni, as_of=as_of)
            latest_eq = None
            if latest_ni is not None:
                for cand in sorted(eq, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == latest_ni.period_end and cand.unit == latest_ni.unit and cand.scale == latest_ni.scale:
                        latest_eq = cand
                        break
            if latest_eq:
                re_ = compute_roe(latest_ni, latest_eq)
                if re_ is not None:
                    inputs.roe = re_

        # Debt-to-equity: long-term debt non-current vs equity at the
        # same period (also balances, so accept both Q-end and FY-end).
        debt = facts.get("LongTermDebtNoncurrent", [])
        if debt and eq:
            latest_eq = se.latest_observation(eq, as_of=as_of)
            latest_debt = None
            if latest_eq is not None:
                for cand in sorted(debt, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == latest_eq.period_end and cand.unit == latest_eq.unit and cand.scale == latest_eq.scale:
                        latest_debt = cand
                        break
            if latest_debt:
                de = compute_debt_to_equity(latest_debt, latest_eq)
                if de is not None:
                    inputs.debt_to_equity = de

        # FCF availability flag (only set True when FCF is positive
        # in matching units / scale). We do NOT fabricate FCF.
        if rev_now and capex_now:
            latest_rev = se.latest_observation(rev_now, as_of=as_of)
            if latest_rev is not None:
                for cand in sorted(capex_now, key=lambda r: (r.period_end, r.filed_at), reverse=True):
                    if cand.period_end == latest_rev.period_end and cand.unit == latest_rev.unit and cand.scale == latest_rev.scale:
                        fcf = compute_fcf(latest_rev, cand)
                        if fcf is not None:
                            inputs.free_cash_flow = fcf
                            if fcf > 0:
                                inputs.free_cash_flow = fcf
                        break

    # Yahoo ratios
    snapshot = None
    try:
        snapshot = fetch_ratio_snapshot(ticker)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("equity.fundamentals.yahoo_failed ticker=%s err=%s", ticker, exc)
    if snapshot:
        if snapshot.trailing_pe is not None and snapshot.trailing_pe > 0:
            inputs.trailing_pe = snapshot.trailing_pe
        if snapshot.price_to_book is not None and snapshot.price_to_book > 0:
            inputs.price_to_book = snapshot.price_to_book
        if snapshot.price_to_sales_trailing_12m is not None and snapshot.price_to_sales_trailing_12m > 0:
            inputs.price_to_sales = snapshot.price_to_sales_trailing_12m
        if (
            snapshot.earnings_per_share_trailing_12m is not None
            and snapshot.price is not None
            and snapshot.price > 0
        ):
            inputs.earnings_yield = (
                snapshot.earnings_per_share_trailing_12m / snapshot.price
            )
        # Stock price / market-cap / quote-timestamp are useful for the
        # dashboard's freshness display.
        # The bundle keeps them in the raw_inputs dict via to_dict()
        # below; we don't need to push them onto EquityInputs.
        if snapshot.quote_timestamp:
            metrics_as_of = max(
                metrics_as_of or snapshot.quote_timestamp,
                snapshot.quote_timestamp,
            )

    inputs.metrics_as_of = metrics_as_of
    inputs.fundamentals = observations

    # Determine whether SEC gave us enough history to consider
    # fundamentals reasonably current.
    has_sufficient_history = False
    if latest_period_end is not None:
        age_days = (datetime.now(timezone.utc) - latest_period_end).days
        if age_days <= EQUITY_MANDATORY["max_stale_days_fundamentals"]:
            has_sufficient_history = True
    # Valuation uses snapshot.quote_timestamp as the freshness gate.
    if snapshot and snapshot.quote_timestamp:
        age_days = (
            datetime.now(timezone.utc) - snapshot.quote_timestamp
        ).days
        if age_days > EQUITY_MANDATORY["max_stale_days_valuation"]:
            inputs.trailing_pe = None
            inputs.price_to_book = None
            inputs.price_to_sales = None
            inputs.earnings_yield = None

    return EquityFundamentalsBundle(
        inputs=inputs,
        observations=observations,
        has_sufficient_history=has_sufficient_history,
        latest_period_end=latest_period_end,
        metrics_as_of=metrics_as_of,
    )


def fetch_etf_fundamentals(
    symbol: str,
    *,
    yahoo_history: Optional[pd.DataFrame] = None,
) -> EtfInputs:
    """ETF metrics (expense ratio, AUM) are only available from Yahoo.
    We surface what Yahoo provides; missing fields stay ``None``.
    """
    inputs = EtfInputs()
    metrics_as_of = None
    try:
        snapshot = fetch_ratio_snapshot(symbol)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("etf.fundamentals.yahoo_failed symbol=%s err=%s", symbol, exc)
        snapshot = None
    if snapshot:
        inputs.expense_ratio = None  # Yahoo chart endpoint does not
        # publish ETF expense ratio or AUM; we leave both ``None`` and
        # the scanner's mandatory check excludes ETFs without them.
        metrics_as_of = snapshot.quote_timestamp
    inputs.metrics_as_of = metrics_as_of
    return inputs


def fetch_crypto_fundamentals(
    symbol: str,
    *,
    yahoo_history: Optional[pd.DataFrame] = None,
) -> CryptoInputs:
    """Crypto inputs from CoinGecko /coins/{id} + Yahoo.

    CoinGecko is free but rate-limited and caps historical at 365
    days. We use Yahoo for daily history and rely on CoinGecko for
    current price + market_cap_rank + total_volume.
    """
    inputs = CryptoInputs()
    metrics_as_of: Optional[datetime] = None
    cg_id = coingecko_id_for(symbol)
    try:
        import requests as _requests

        resp = _requests.get(
            f"https://api.coingecko.com/api/v3/coins/{cg_id}",
            params={"localization": "false", "tickers": "false", "community_data": "false", "developer_data": "false"},
            timeout=15.0,
        )
        if resp.status_code == 200:
            data = resp.json() or {}
            market_cap_rank = data.get("market_cap_rank")
            if isinstance(market_cap_rank, int):
                inputs.market_cap_rank = market_cap_rank
            last_updated = data.get("last_updated")
            if isinstance(last_updated, str) and last_updated:
                try:
                    metrics_as_of = datetime.fromisoformat(
                        last_updated.replace("Z", "+00:00")
                    )
                except ValueError:
                    metrics_as_of = None
            # developer_activity_score is intentionally None until we
            # plug in a real provider; missing values never become zero.
    except Exception as exc:  # noqa: BLE001
        LOG.warning("crypto.fundamentals.coingecko_failed symbol=%s err=%s", symbol, exc)
    inputs.metrics_as_of = metrics_as_of
    return inputs


# ---------------------------------------------------------------------------
# Build scoring inputs from fundamentals + indicators.
# ---------------------------------------------------------------------------


def build_equity_inputs(
    *,
    fundamentals: EquityFundamentalsBundle,
    indicators: Optional[IndicatorSet] = None,
) -> EquityInputs:
    """Merge the fundamental and technical sub-score inputs.

    Indicators provide the momentum / risk sub-scores (returns,
    volatility, drawdown, RSI). The ``metrics_as_of`` on the inputs is
    the most-recent SEC filing timestamp; ``market_data_as_of`` is
    the latest bar's date (from the indicator set).
    """
    inputs = fundamentals.inputs
    if indicators is not None and inputs.metrics_as_of is None:
        inputs.metrics_as_of = indicators.computed_at
    elif indicators is not None:
        if (
            inputs.metrics_as_of is None
            or indicators.computed_at > inputs.metrics_as_of
        ):
            inputs.metrics_as_of = indicators.computed_at

    # Phase 4A: separate market-data timestamp.  This is the latest
    # bar's date in the Yahoo history; freshness is tracked
    # independently of the GAAP filing date so a stale quote
    # disqualifies the snapshot while old GAAP filings do not.
    if indicators is not None:
        inputs.market_data_as_of = indicators.observation_as_of

    if indicators is not None:
        inputs.return_3m = indicators.return_3m
        inputs.return_1y = indicators.return_1y
        inputs.rsi_14 = indicators.rsi_14
        inputs.volatility_30d = indicators.volatility_30d
        inputs.max_drawdown = indicators.max_drawdown
        inputs.beta = None  # Beta not available from Yahoo chart endpoint.

    return inputs


# ---------------------------------------------------------------------------
# Scanner service.
# ---------------------------------------------------------------------------


@dataclass
class ScanError:
    symbol: str
    reason: str


@dataclass
class ScanReport:
    job_id: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    universe_kind: str = ""
    universe_size: int = 0
    scanned: int = 0
    skipped: int = 0
    persisted: int = 0
    actionable: int = 0
    skipped_detail: List[ScanError] = field(default_factory=list)
    snapshots: List[Dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "universe_kind": self.universe_kind,
            "universe_size": self.universe_size,
            "scanned": self.scanned,
            "skipped": self.skipped,
            "persisted": self.persisted,
            "actionable": self.actionable,
            "skipped_detail": [
                {"symbol": e.symbol, "reason": e.reason}
                for e in self.skipped_detail
            ],
            "snapshots": list(self.snapshots),
        }


def _new_job_id() -> str:
    return hashlib.sha1(
        f"{datetime.now(timezone.utc).isoformat()}".encode("utf-8")
    ).hexdigest()[:16]


def _ensure_yahoo_history(
    symbol: str, asset_kind: str, required_bars: int
) -> Optional[pd.DataFrame]:
    """Fetch daily history from Yahoo, repeating with longer ranges if
    needed to satisfy the requested minimum bar count.

    Equity / ETF default 5y; crypto default max (~2y on Yahoo). We do
    not fabricate bars - if Yahoo returns nothing, we propagate
    ``None`` so the scanner can report insufficient data.
    """
    df = fetch_yahoo_history(symbol, asset_kind=asset_kind)
    if len(df) >= required_bars:
        return df
    # Try a longer range (already used max for crypto; equity/ETF try
    # 10y for further backfill).
    if asset_kind == "crypto":
        return df if len(df) > 0 else None
    df_long = fetch_yahoo_history(symbol, asset_kind=asset_kind, range_override="10y")
    return df_long if len(df_long) > 0 else (df if len(df) > 0 else None)


def scan_one(
    symbol: str,
    asset_kind: str,
    *,
    job_id: Optional[str] = None,
    now: Optional[datetime] = None,
    user_agent: str = DEFAULT_USER_AGENT,
    min_history_bars: int = 250,
    as_of: Optional[datetime] = None,
    universe_kind: Optional[str] = None,
    universe_size: Optional[int] = None,
    scan_job_id: Optional[str] = None,
) -> Tuple[Optional[ResearchScore], Optional[ScanError], List[FundamentalObservation], Optional[IndicatorSet]]:
    """Score a single symbol. Returns (score, error, observations, indicators).

    score is None when the symbol failed. error is populated when the
    symbol was skipped.

    Phase 4A: ``as_of`` is the back-test cutoff.  When provided we
    forward it to :func:`sec_edgar.fetch_all_metrics` and to
    :func:`compute_indicators` so neither helper can leak future
    observations into the score.

    Phase 4A: ``scan_job_id`` / ``universe_kind`` / ``universe_size`` are
    forwarded to :func:`record_research_snapshot` so every persisted
    row carries the scheduler provenance.  ``scan_job_id`` defaults
    to the local ``job_id`` argument when the caller does not pass one.
    """
    now = now or datetime.now(timezone.utc)
    sym = symbol.strip().upper()
    job_id = job_id or _new_job_id()
    effective_scan_job_id = scan_job_id or job_id

    # 1. Historical price data.
    df = _ensure_yahoo_history(sym, asset_kind, required_bars=min_history_bars)
    if df is None or len(df) < min_history_bars:
        # Crypto case may have less history; allow a smaller window.
        crypto_min = 90 if asset_kind == "crypto" else min_history_bars
        if asset_kind == "crypto" and df is not None and len(df) >= crypto_min:
            pass
        else:
            return None, ScanError(
                sym,
                f"insufficient price history: {len(df) if df is not None else 0} bars; need {min_history_bars if asset_kind != 'crypto' else crypto_min}",
            ), [], None

    indicators: Optional[IndicatorSet] = None
    observation_as_of: Optional[datetime] = None
    if df is not None and len(df) > 0:
        indicators = compute_indicators(
            sym, df, asset_kind=asset_kind, as_of=as_of
        )
        observation_as_of = indicators.observation_as_of

    # 2. Fundamentals + scoring inputs.
    if asset_kind == "stock":
        fundamentals = fetch_equity_fundamentals(
            sym, yahoo_history=df, user_agent=user_agent, as_of=as_of
        )
        inputs = build_equity_inputs(fundamentals=fundamentals, indicators=indicators)
        observations = fundamentals.observations
        score = score_equity(sym, inputs, now=now)
    elif asset_kind == "etf":
        fundamentals = fetch_etf_fundamentals(sym, yahoo_history=df)
        inputs = fundamentals
        inputs.metrics_as_of = (
            indicators.computed_at if indicators else fundamentals.metrics_as_of
        )
        if indicators is not None:
            inputs.market_data_as_of = indicators.observation_as_of
            inputs.return_3m = indicators.return_3m
            inputs.return_1y = indicators.return_1y
            inputs.volatility_30d = indicators.volatility_30d
        observations = []
        score = score_etf(sym, inputs, now=now)
    elif asset_kind == "crypto":
        fundamentals = fetch_crypto_fundamentals(sym, yahoo_history=df)
        inputs = fundamentals
        if indicators is not None:
            inputs.market_data_as_of = indicators.observation_as_of
            inputs.return_3m = indicators.return_3m
            inputs.return_1y = indicators.return_1y
            inputs.volatility_30d = indicators.volatility_30d
            inputs.max_drawdown = indicators.max_drawdown
        observations = []
        score = score_crypto(sym, inputs, now=now)
    else:
        return None, ScanError(sym, f"unknown asset_kind '{asset_kind}'"), [], indicators

    # 3. Persist with full provenance (Phase 4A).  ``scan_job_id``
    # and ``universe_kind``/``universe_size`` ride along so every
    # snapshot can be attributed to its scheduler run.
    indicator_metrics = (
        indicators.to_dict() if indicators is not None else None
    )
    try:
        snap = db.record_research_snapshot(
            score=score,
            raw_inputs=score.raw_inputs,
            indicator_metrics=indicator_metrics,
            sources=[
                {"kind": "yahoo", "symbol": sym},
                {"kind": "sec_edgar", "symbol": sym},
            ] if asset_kind == "stock" else [{"kind": "yahoo", "symbol": sym}],
            observation_as_of=observation_as_of,
            computed_at=indicators.computed_at if indicators else now,
            scan_job_id=effective_scan_job_id,
            universe_kind=universe_kind,
            universe_size=universe_size,
            observations=observations,
            unsupported_fields=score.unsupported_fields,
        )
    except Exception as exc:  # noqa: BLE001
        return None, ScanError(sym, f"persist_failed: {exc}"), observations, indicators

    return score, None, observations, indicators


def scan_universe(
    symbols: Iterable[str],
    *,
    asset_kind: str,
    job_id: Optional[str] = None,
    min_history_bars: int = 250,
    user_agent: str = DEFAULT_USER_AGENT,
    as_of: Optional[datetime] = None,
) -> ScanReport:
    job_id = job_id or _new_job_id()
    symbols_list = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    report = ScanReport(
        job_id=job_id,
        started_at=datetime.now(timezone.utc),
        universe_kind=asset_kind,
        universe_size=len(symbols_list),
    )

    for sym in symbols_list:
        report.scanned += 1
        score, err, _observations, _indicators = scan_one(
            sym,
            asset_kind,
            job_id=job_id,
            min_history_bars=min_history_bars,
            user_agent=user_agent,
            as_of=as_of,
            universe_kind=asset_kind,
            universe_size=len(symbols_list),
            scan_job_id=job_id,
        )
        if err is not None:
            report.skipped += 1
            report.skipped_detail.append(err)
            try:
                db.record_scan_error(
                    symbol=sym,
                    asset_kind=asset_kind,
                    reason=err.reason,
                )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("scanner.record_scan_error_failed symbol=%s err=%s", sym, exc)
            continue
        if score is None:
            report.skipped += 1
            report.skipped_detail.append(ScanError(sym, "score_unavailable"))
            try:
                db.record_scan_error(
                    symbol=sym,
                    asset_kind=asset_kind,
                    reason="score_unavailable",
                )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("scanner.record_scan_error_failed symbol=%s err=%s", sym, exc)
            continue
        report.persisted += 1
        if score.is_actionable:
            report.actionable += 1
        report.snapshots.append(score.to_dict())

    report.finished_at = datetime.now(timezone.utc)
    return report


def top_opportunities(
    *,
    asset_kind: str,
    model_id: str,
    limit: int = 25,
) -> List[ResearchScore]:
    """Return actionable, non-stale snapshots in score-descending order."""
    snaps = db.top_research_snapshots(
        model_id=model_id,
        asset_kind=asset_kind,
        actionable_only=True,
        exclude_stale=True,
        limit=limit,
    )
    return [
        ResearchScore(
            symbol=s.symbol,
            asset_kind=s.asset_kind,
            model_id=s.model_id,
            model_version=s.scoring_model_version,
            model_score=s.overall_score,
            valuation_score=s.valuation_score,
            quality_score=s.quality_score,
            growth_score=s.growth_score,
            momentum_score=s.momentum_score,
            risk_score=s.risk_score,
            data_completeness=s.data_completeness,
            category_coverage=s.category_coverage,
            required_evidence_met=s.required_evidence_met,
            is_stale=s.is_stale,
            is_actionable=s.is_actionable,
            rationale=s.rationale,
            positives=s.positives,
            negatives=s.negatives,
            risks=s.risks,
            missing_metrics=s.missing_metrics,
            metrics_as_of=s.metrics_as_of,
            data_freshness_days=s.data_freshness_days,
            raw_inputs=s.raw_inputs,
        )
        for s in snaps
    ]


__all__ = [
    "DEFAULT_CRYPTO_UNIVERSE",
    "DEFAULT_EQUITY_UNIVERSE",
    "DEFAULT_ETF_UNIVERSE",
    "EQUITY_MODEL_VERSION",
    "ETF_MODEL_VERSION",
    "CRYPTO_MODEL_VERSION",
    "EquityFundamentalsBundle",
    "ScanError",
    "ScanReport",
    "build_equity_inputs",
    "coingecko_id_for",
    "fetch_crypto_fundamentals",
    "fetch_equity_fundamentals",
    "fetch_etf_fundamentals",
    "fetch_yahoo_history",
    "scan_one",
    "scan_universe",
    "top_opportunities",
    "yahoo_symbol_for",
]
