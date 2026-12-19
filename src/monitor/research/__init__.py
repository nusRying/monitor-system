"""Investment research and opportunity discovery module (Phase 3B).

The package is organised as:

- ``models.scoring``     - three independent scoring models
  (equity / etf / crypto) with documented starting weights.
- ``models.scanner``     - the production research service used by
  both the dashboard ``/api/research/scan`` endpoint and the
  persistent research scheduler.
- ``providers.sec_edgar`` - ticker -> CIK + companyfacts API + ratio
  derivations + dedup + fiscal-period matching.
- ``providers.yahoo_ratios`` - Yahoo Finance ratios / quote snapshot.
- ``technical.indicators` - SMA / EMA / RSI / MACD / returns /
  volatility / drawdown / 52w / support-resistance.
- ``news.sec_atom`` / ``news.hackernews`` - SEC filings feed and HN
  search; dedup via ``news_items.fingerprint``.
- ``reports`` - daily / weekly Markdown reports for the Telegram
  dispatcher.
"""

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
    MODEL_RULES,
    MODEL_VERSION,
    ResearchScore,
    score_crypto,
    score_equity,
    score_etf,
)
from monitor.research.models.scanner import (
    DEFAULT_CRYPTO_UNIVERSE,
    DEFAULT_EQUITY_UNIVERSE,
    DEFAULT_ETF_UNIVERSE,
    EquityFundamentalsBundle,
    ScanError,
    ScanReport,
    build_equity_inputs,
    coingecko_id_for,
    fetch_crypto_fundamentals,
    fetch_equity_fundamentals,
    fetch_etf_fundamentals,
    fetch_yahoo_history,
    scan_one,
    scan_universe,
    top_opportunities,
    yahoo_symbol_for,
)
from monitor.research.news.ingest import (
    ingest_hackernews,
    ingest_sec_filings,
)
from monitor.research.providers.sec_edgar import (
    DEFAULT_USER_AGENT,
    FUNDAMENTAL_VALUES_FOR_TESTS,
    ForeignIssuerError,
    FundamentalValue,
    SecEdgarError,
    SecEdgarRateLimited,
    compute_debt_to_equity,
    compute_fcf,
    compute_gross_margin,
    compute_operating_margin,
    compute_roe,
    compute_yoy,
    concept_for,
    configure_rate_limit,
    fetch_all_metrics,
    fetch_company_facts,
    fetch_concept,
    fetch_metric,
    latest_period,
    metric_slug,
    prior_year_period,
    reset_ticker_table_cache,
    resolve_cik,
    resolve_ciks,
)


# Backwards-compatible alias used by older tests / dashboard mocks.
fetch_metrics_for_ticker = fetch_all_metrics
from monitor.research.providers.yahoo_ratios import (
    YahooRatioSnapshot,
    fetch_ratio_snapshot,
)
from monitor.research.reports import (
    ReportPayload,
    build_daily_payload,
    build_weekly_payload,
    render_markdown,
    save_report,
)
from monitor.research.technical.indicators import (
    IndicatorSet,
    compute_indicators,
)
from monitor.storage import database as db

latest_reports = db.latest_reports
recent_news = db.recent_news

DEFAULT_EQUITY_UNIVERSE = DEFAULT_EQUITY_UNIVERSE
DEFAULT_ETF_UNIVERSE = DEFAULT_ETF_UNIVERSE
DEFAULT_CRYPTO_UNIVERSE = DEFAULT_CRYPTO_UNIVERSE

__all__ = [
    "CRYPTO_MANDATORY",
    "CRYPTO_MODEL_VERSION",
    "CRYPTO_WEIGHTS",
    "CryptoInputs",
    "DEFAULT_CRYPTO_UNIVERSE",
    "DEFAULT_EQUITY_UNIVERSE",
    "DEFAULT_ETF_UNIVERSE",
    "EQUITY_MANDATORY",
    "EQUITY_MODEL_VERSION",
    "ETF_MANDATORY",
    "ETF_MODEL_VERSION",
    "EquityFundamentalsBundle",
    "EquityInputs",
    "EtfInputs",
    "FUNDAMENTAL_VALUES_FOR_TESTS",
    "ForeignIssuerError",
    "FundamentalObservation",
    "FundamentalValue",
    "IndicatorSet",
    "MODEL_RULES",
    "MODEL_VERSION",
    "ReportPayload",
    "ResearchScore",
    "ScanError",
    "ScanReport",
    "SecEdgarError",
    "SecEdgarRateLimited",
    "YahooRatioSnapshot",
    "build_daily_payload",
    "build_equity_inputs",
    "build_weekly_payload",
    "coingecko_id_for",
    "compute_debt_to_equity",
    "compute_fcf",
    "compute_gross_margin",
    "compute_operating_margin",
    "compute_roe",
    "compute_yoy",
    "compute_indicators",
    "configure_rate_limit",
    "concept_for",
    "fetch_all_metrics",
    "fetch_company_facts",
    "fetch_concept",
    "fetch_metrics_for_ticker",
    "fetch_crypto_fundamentals",
    "fetch_equity_fundamentals",
    "fetch_etf_fundamentals",
    "fetch_metric",
    "fetch_yahoo_history",
    "fetch_ratio_snapshot",
    "ingest_hackernews",
    "ingest_sec_filings",
    "latest_period",
    "latest_reports",
    "metric_slug",
    "prior_year_period",
    "recent_news",
    "render_markdown",
    "reset_ticker_table_cache",
    "resolve_cik",
    "resolve_ciks",
    "save_report",
    "scan_one",
    "scan_universe",
    "score_crypto",
    "score_equity",
    "score_etf",
    "top_opportunities",
    "yahoo_symbol_for",
]
