"""Investment research and opportunity discovery module.

Phase 3 adds three independent layers on top of the existing price
monitor:

- ``providers.sec_edgar`` - SEC EDGAR fundamentals (free, public XBRL).
- ``providers.yahoo_ratios`` - Yahoo Finance ratios and metadata.
- ``technical.indicators`` - deterministic technical indicators.
- ``models.scoring`` - equity / ETF / crypto scoring models.
- ``models.scanner`` - universe scan and persistence.
- ``news`` - SEC filings + Hacker News ingestion.
- ``reports`` - daily/weekly Markdown reports.
"""

from monitor.research.models.scanner import (
    DEFAULT_CRYPTO_UNIVERSE,
    DEFAULT_EQUITY_UNIVERSE,
    DEFAULT_ETF_UNIVERSE,
    ScanResult,
    scan_universe,
    top_opportunities,
)
from monitor.research.models.scoring import (
    CryptoInputs,
    EquityInputs,
    EtfInputs,
    ResearchScore,
    score_crypto,
    score_equity,
    score_etf,
)
from monitor.research.news.ingest import ingest_hackernews, ingest_sec_filings
from monitor.research.providers.aggregator import AggregatedMetric, fetch_metrics_for_ticker
from monitor.research.providers.sec_edgar import (
    CONCEPT_REGISTRY,
    FundamentalPeriod,
    SecEdgarError,
    SecEdgarRateLimited,
    fetch_concept,
    fetch_submissions,
    normalize_cik,
    ticker_to_cik_map,
)
from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot, fetch_ratio_snapshot
from monitor.research.reports import (
    ReportPayload,
    build_daily_payload,
    build_weekly_payload,
    render_markdown,
    save_report,
)
from monitor.research.technical.indicators import IndicatorSet, compute_indicators
from monitor.storage import database as db

recent_news = db.recent_news
latest_reports = db.latest_reports

__all__ = [
    "AggregatedMetric",
    "CONCEPT_REGISTRY",
    "CryptoInputs",
    "DEFAULT_CRYPTO_UNIVERSE",
    "DEFAULT_EQUITY_UNIVERSE",
    "DEFAULT_ETF_UNIVERSE",
    "EquityInputs",
    "EtfInputs",
    "FundamentalPeriod",
    "IndicatorSet",
    "ResearchScore",
    "ScanResult",
    "SecEdgarError",
    "SecEdgarRateLimited",
    "YahooRatioSnapshot",
    "compute_indicators",
    "fetch_concept",
    "fetch_metrics_for_ticker",
    "fetch_ratio_snapshot",
    "fetch_submissions",
    "normalize_cik",
    "scan_universe",
    "score_crypto",
    "score_equity",
    "score_etf",
    "ticker_to_cik_map",
    "top_opportunities",
]
