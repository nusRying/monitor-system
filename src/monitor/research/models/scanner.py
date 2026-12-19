"""Investment opportunity scanner.

Given a universe (a list of equity/ETF/crypto symbols) and the
``monitor.research.providers`` infrastructure, the scanner:

1. Fetches fundamentals (SEC + Yahoo ratios) for each equity ticker.
2. Fetches technical indicators (SMA / EMA / RSI / MACD / 52w / vol)
   from the cached price history.
3. Runs the asset-kind-specific scoring model.
4. Persists a versioned :class:`ResearchSnapshot` per symbol.

Scanning is honest about missing data: a symbol with no fundamentals
gets an ``is_complete=False`` snapshot and a low overall score; we do
not invent metrics to lift it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from monitor.core.logging import get_logger
from monitor.research.models.scoring import (
    CRYPTO_MODEL_VERSION,
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
    EquityInputs,
    EtfInputs,
    CryptoInputs,
    ResearchScore,
    score_crypto,
    score_equity,
    score_etf,
)
from monitor.research.providers.aggregator import (
    AggregatedMetric,
    fetch_metrics_for_ticker,
)
from monitor.research.providers.sec_edgar import (
    CONCEPT_REGISTRY,
    SecEdgarError,
    SecEdgarRateLimited,
)
from monitor.research.providers.yahoo_ratios import fetch_ratio_snapshot
from monitor.research.technical.indicators import compute_indicators
from monitor.storage import database as db

LOG = get_logger(__name__)


def _safe_div(num: Optional[float], den: Optional[float]) -> Optional[float]:
    if num is None or den is None or den == 0:
        return None
    return num / den


def _yoy(metric_name: str, current: Optional[float], prior: Optional[float]) -> Optional[float]:
    if current is None or prior is None or prior == 0:
        return None
    return (current - prior) / abs(prior)


def _safe_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _resolve_dispatcher(record_alert=False):
    """Return a no-op dispatcher for the scanner's runner.

    The scanner runs in-process during tests; real notifications go
    through ``monitor.worker``. Returning ``None`` is fine.
    """
    return None


# ---------------------------------------------------------------------------
# Default universe (Phase 3 starting configuration).
# ---------------------------------------------------------------------------


DEFAULT_EQUITY_UNIVERSE: List[str] = [
    "NVDA",
    "AMD",
    "MSFT",
    "GOOGL",
    "AVGO",
    "TSM",
    "AAPL",
    "AMZN",
    "META",
    "NFLX",
]

DEFAULT_ETF_UNIVERSE: List[str] = [
    "SPY",
    "QQQ",
    "VOO",
    "VTI",
    "DIA",
    "IWM",
]

DEFAULT_CRYPTO_UNIVERSE: List[str] = [
    "COIN:bitcoin",
    "COIN:ethereum",
    "COIN:solana",
]


# ---------------------------------------------------------------------------
# Equity scoring wiring
# ---------------------------------------------------------------------------


def build_equity_inputs(
    symbol: str,
    *,
    sec_provider,
    yahoo_provider=fetch_ratio_snapshot,
) -> Tuple[EquityInputs, Dict[str, AggregatedMetric]]:
    fundamentals: Dict[str, AggregatedMetric] = {}
    try:
        fundamentals = fetch_metrics_for_ticker(
            symbol, sec_provider=sec_provider, metrics=list(CONCEPT_REGISTRY.keys())
        )
    except (SecEdgarError, SecEdgarRateLimited) as exc:
        LOG.warning("scanner.sec.failed symbol=%s err=%s", symbol, exc)

    # Ratios (Yahoo).
    snapshot = None
    try:
        snapshot = yahoo_provider(symbol)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("scanner.yahoo.failed symbol=%s err=%s", symbol, exc)

    rev = fundamentals.get("revenue")
    ni = fundamentals.get("net_income")
    eps = fundamentals.get("eps_diluted")
    assets = fundamentals.get("total_assets")
    liab = fundamentals.get("total_liabilities")
    equity = fundamentals.get("stockholders_equity")
    debt = fundamentals.get("long_term_debt")
    ocf = fundamentals.get("operating_cash_flow")
    capex = fundamentals.get("capital_expenditures")
    shares = fundamentals.get("weighted_avg_shares_diluted")

    # YoY growth uses the previous period (sorted in AggregatedMetric).
    rev_yoy = _yoy("revenue", _safe_float(rev.value) if rev else None, _safe_float(rev.prior) if rev else None)
    ni_yoy = _yoy("net_income", _safe_float(ni.value) if ni else None, _safe_float(ni.prior) if ni else None)
    fcf = (
        (_safe_float(ocf.value) if ocf else None)
        and ((_safe_float(ocf.value) if ocf else 0) - (_safe_float(capex.value) if capex else 0))
    )
    if isinstance(fcf, bool):  # `and` chain
        fcf = None
    if ocf and capex:
        try:
            fcf = float(ocf.value) - float(capex.value)
        except (TypeError, ValueError):
            fcf = None

    # Margins: not directly available from XBRL concepts here (would
    # need GrossProfit and OperatingIncomeLoss filtered by frame);
    # we surface them as ``None`` rather than fabricate.
    gross_margin = None
    operating_margin = None
    roe = None
    debt_to_equity = _safe_div(_safe_float(debt.value) if debt else None, _safe_float(equity.value) if equity else None)
    fcf_positive = (fcf is not None and fcf > 0) if fcf is not None else None

    trailing_pe = snapshot.trailing_pe if snapshot else None
    price_to_book = snapshot.price_to_book if snapshot else None
    price_to_sales = snapshot.price_to_sales_trailing_12m if snapshot else None
    earnings_yield = _safe_div(_safe_float(snapshot.earnings_per_share_trailing_12m) if snapshot else None, snapshot.price if snapshot else None)
    book_value = snapshot.book_value if snapshot else None

    return (
        EquityInputs(
            trailing_pe=trailing_pe,
            price_to_book=price_to_book,
            price_to_sales=price_to_sales,
            earnings_yield=earnings_yield,
            gross_margin=gross_margin,
            operating_margin=operating_margin,
            roe=roe,
            debt_to_equity=debt_to_equity,
            free_cash_flow_positive=fcf_positive,
            revenue_yoy=rev_yoy,
            earnings_yoy=ni_yoy,
            fcf_yoy=None,  # we don't have historical FCF here
            return_3m=None,
            return_1y=None,
            rsi_14=None,
            volatility_30d=None,
            max_drawdown=None,
            beta=None,
        ),
        fundamentals,
    )


def build_etf_inputs(symbol: str, *, yahoo_provider=fetch_ratio_snapshot) -> EtfInputs:
    snapshot = None
    try:
        snapshot = yahoo_provider(symbol)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("scanner.yahoo.failed symbol=%s err=%s", symbol, exc)
    return EtfInputs(
        aum=None,  # Yahoo doesn't expose AUM on this endpoint.
        expense_ratio=None,
        return_3m=None,
        return_1y=None,
        volatility_30d=None,
        tracking_error=None,
    )


def build_crypto_inputs(symbol: str, *, yahoo_provider=fetch_ratio_snapshot) -> CryptoInputs:
    snapshot = None
    try:
        snapshot = yahoo_provider(symbol.replace("COIN:", ""))
    except Exception as exc:  # noqa: BLE001
        LOG.warning("scanner.yahoo.failed symbol=%s err=%s", symbol, exc)
    return CryptoInputs(
        return_3m=None,
        return_1y=None,
        volatility_30d=None,
        max_drawdown=None,
        market_cap_rank=None,
        developer_activity_score=None,
    )


# ---------------------------------------------------------------------------
# Scanner entry point
# ---------------------------------------------------------------------------


@dataclass
class ScanResult:
    snapshots: List[ResearchScore] = field(default_factory=list)
    scanned: int = 0
    skipped: int = 0

    def to_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "skipped": self.skipped,
            "snapshots": [s.to_dict() for s in self.snapshots],
        }


def scan_universe(
    symbols: Iterable[str],
    *,
    asset_kind: str,
    sec_provider=None,
    yahoo_provider=fetch_ratio_snapshot,
    technical_dfs: Optional[Dict[str, pd.DataFrame]] = None,
) -> ScanResult:
    """Score every ticker in ``symbols`` for the given ``asset_kind``.

    ``technical_dfs`` maps symbol -> price history DataFrame (from the
    cache) so the scanner can compute technicals. Missing keys are
    skipped silently.
    """
    technical_dfs = technical_dfs or {}
    result = ScanResult()
    for symbol in symbols:
        result.scanned += 1
        try:
            if asset_kind == "stock":
                inputs, _fundamentals = build_equity_inputs(
                    symbol, sec_provider=sec_provider, yahoo_provider=yahoo_provider
                )
                df = technical_dfs.get(symbol)
                if df is not None and not df.empty:
                    indicators = compute_indicators(symbol, df)
                    inputs = EquityInputs(
                        trailing_pe=inputs.trailing_pe,
                        price_to_book=inputs.price_to_book,
                        price_to_sales=inputs.price_to_sales,
                        earnings_yield=inputs.earnings_yield,
                        gross_margin=inputs.gross_margin,
                        operating_margin=inputs.operating_margin,
                        roe=inputs.roe,
                        debt_to_equity=inputs.debt_to_equity,
                        free_cash_flow_positive=inputs.free_cash_flow_positive,
                        revenue_yoy=inputs.revenue_yoy,
                        earnings_yoy=inputs.earnings_yoy,
                        fcf_yoy=inputs.fcf_yoy,
                        return_3m=_yoy_pct(indicators.return_3m),
                        return_1y=_yoy_pct(indicators.return_1y),
                        rsi_14=indicators.rsi_14,
                        volatility_30d=indicators.volatility_30d,
                        max_drawdown=indicators.max_drawdown,
                        beta=None,
                    )
                score = score_equity(symbol, inputs)
            elif asset_kind == "etf":
                inputs = build_etf_inputs(symbol, yahoo_provider=yahoo_provider)
                df = technical_dfs.get(symbol)
                if df is not None and not df.empty:
                    indicators = compute_indicators(symbol, df)
                    inputs = EtfInputs(
                        aum=inputs.aum,
                        expense_ratio=inputs.expense_ratio,
                        return_3m=_yoy_pct(indicators.return_3m),
                        return_1y=_yoy_pct(indicators.return_1y),
                        volatility_30d=indicators.volatility_30d,
                        tracking_error=inputs.tracking_error,
                    )
                score = score_etf(symbol, inputs)
            elif asset_kind == "crypto":
                inputs = build_crypto_inputs(symbol, yahoo_provider=yahoo_provider)
                df = technical_dfs.get(symbol)
                if df is not None and not df.empty:
                    indicators = compute_indicators(symbol, df)
                    inputs = CryptoInputs(
                        return_3m=_yoy_pct(indicators.return_3m),
                        return_1y=_yoy_pct(indicators.return_1y),
                        volatility_30d=indicators.volatility_30d,
                        max_drawdown=indicators.max_drawdown,
                        market_cap_rank=inputs.market_cap_rank,
                        developer_activity_score=inputs.developer_activity_score,
                    )
                score = score_crypto(symbol, inputs)
            else:
                LOG.warning("scanner.unknown_kind kind=%s", asset_kind)
                result.skipped += 1
                continue
        except Exception as exc:  # noqa: BLE001
            LOG.warning("scanner.failed symbol=%s kind=%s err=%s", symbol, asset_kind, exc)
            result.skipped += 1
            continue
        result.snapshots.append(score)
        # Persist versioned snapshot.
        try:
            db.record_research_snapshot(
                symbol=score.symbol,
                asset_kind=score.asset_kind,
                model_id=score.model_id,
                scoring_model_version=score.model_id.split("-")[-1],
                overall_score=score.overall_score,
                valuation_score=score.valuation_score,
                quality_score=score.quality_score,
                growth_score=score.growth_score,
                momentum_score=score.momentum_score,
                risk_score=score.risk_score,
                data_completeness=score.data_completeness,
                rationale=score.rationale,
                risks=score.risks,
                positives=score.positives,
                negatives=score.negatives,
                is_complete=score.is_complete,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("scanner.persist_failed symbol=%s err=%s", symbol, exc)
    return result


def _yoy_pct(value) -> Optional[float]:
    """``IndicatorSet`` already returns percent values; pass through."""
    return _safe_float(value)


def top_opportunities(
    *, asset_kind: str, model_id: str, limit: int = 25
) -> List[ResearchScore]:
    """Return the highest-scoring snapshots for an asset kind."""
    rows = db.top_research_snapshots(model_id=model_id, asset_kind=asset_kind, limit=limit)
    out: List[ResearchScore] = []
    for r in rows:
        import json as _json

        out.append(
            ResearchScore(
                symbol=r.symbol,
                asset_kind=r.asset_kind,
                model_id=r.model_id,
                overall_score=r.overall_score,
                valuation_score=r.valuation_score,
                quality_score=r.quality_score,
                growth_score=r.growth_score,
                momentum_score=r.momentum_score,
                risk_score=r.risk_score,
                data_completeness=r.data_completeness,
                rationale=_safe_json(r.rationale_json),
                positives=list(_safe_json(r.positives_json).keys()) if isinstance(_safe_json(r.positives_json), dict) else _safe_json(r.positives_json) or [],
                negatives=list(_safe_json(r.negatives_json).keys()) if isinstance(_safe_json(r.negatives_json), dict) else _safe_json(r.negatives_json) or [],
                risks=_safe_json(r.risks_json) or [],
                is_complete=r.is_complete,
            )
        )
    return out


def _safe_json(s: str):
    import json as _json

    if not s:
        return {}
    try:
        return _json.loads(s)
    except ValueError:
        return {}


__all__ = [
    "DEFAULT_CRYPTO_UNIVERSE",
    "DEFAULT_EQUITY_UNIVERSE",
    "DEFAULT_ETF_UNIVERSE",
    "CRYPTO_MODEL_VERSION",
    "EQUITY_MODEL_VERSION",
    "ETF_MODEL_VERSION",
    "ScanResult",
    "build_crypto_inputs",
    "build_equity_inputs",
    "build_etf_inputs",
    "scan_universe",
    "top_opportunities",
]
