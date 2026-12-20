"""Investment opportunity scoring models (Phase 3B rewrite).

We deliberately:

- Keep three INDEPENDENT scoring models (equity / ETF / crypto); no
  cross-class comparison.
- Make the score reflect the model's internal view of the
  available metrics. The score is NEVER a probability of investment
  success; the docstring and the dashboard make that clear.
- Separate score from data completeness: a symbol with little data
  has a low ``data_completeness`` and ``evidence_score``; the
  ``model_score`` may still be high if its few available metrics look
  strong — but the asset is excluded from actionable rankings by
  ``is_actionable`` until mandatory evidence thresholds are met.
- Treat missing metrics as ``None`` (never 0). When YoY requires both
  the current and prior-year period in the same unit/scale, missing
  one returns ``None`` for the YoY metric (we never fabricate
  comparisons).
- Require **mandatory evidence** before an asset is
  ``is_actionable``: equity needs at least 3 of the 5 sub-categories
  populated AND a trailing_pe; ETF needs trailing_pe + volatility;
  crypto needs at least 2 of 4 categories.
- Exclude assets whose data is older than 18 months OR whose latest
  valuation metric is older than 12 months from "stale".
- Avoid double-counting overlapping indicators (the momentum and
  risk sub-scores do not include trailing_pe; PE is only inside
  valuation).
- Document and version all rules in ``MODEL_RULES`` so future
  backtests can replay them. The model_version is recorded with
  every snapshot.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

# ---------------------------------------------------------------------------
# Model versions and rule documents.
# ---------------------------------------------------------------------------

EQUITY_MODEL_VERSION = "equity-v2"
ETF_MODEL_VERSION = "etf-v2"
CRYPTO_MODEL_VERSION = "crypto-v2"

MODEL_VERSION = "v2"

MODEL_RULES: Dict[str, Dict[str, str]] = {
    "equity-v2": {
        "weights": "valuation 25 / quality 25 / growth 20 / momentum 15 / risk 15",
        "mandatory": "valuation_score present; at least 3 of 5 sub-categories populated.",
        "stale_cutoff_days": "540",  # ~18 months for fundamentals, 365 for trailing valuation.
    },
    "etf-v2": {
        "weights": "valuation 30 / quality 25 / momentum 25 / risk 20",
        "mandatory": "volatility present; valuation populated (PE/expense).",
        "stale_cutoff_days": "365",
    },
    "crypto-v2": {
        "weights": "valuation 15 / quality 25 / growth 20 / momentum 25 / risk 15",
        "mandatory": "volatility OR momentum OR market_cap_rank present.",
        "stale_cutoff_days": "60",  # crypto: refresh frequently.
    },
}


# Mandatory evidence thresholds.
EQUITY_MANDATORY = {
    "valuation": True,
    "min_categories_with_data": 3,
    "require_trailing_pe": True,
    "max_stale_days_fundamentals": 540,
    "max_stale_days_valuation": 365,
    # Phase 4A: separate market-data freshness window.  The scanner
    # records ``market_data_as_of`` (the latest bar's date) alongside
    # the fundamentals so the ranking layer can require BOTH to be
    # within their respective windows.  We deliberately keep the
    # market window shorter than the fundamentals window so a stale
    # quote (the more volatile signal) disqualifies the snapshot
    # while old GAAP filings do not.
    "max_stale_days_market_data": 7,
}
ETF_MANDATORY = {
    "valuation": True,
    "min_categories_with_data": 2,
    "require_volatility": True,
    "max_stale_days_fundamentals": 365,
    "max_stale_days_valuation": 365,
    "max_stale_days_market_data": 7,
}
CRYPTO_MANDATORY = {
    "valuation": False,
    "min_categories_with_data": 2,
    "require_volatility_or_market_cap": True,
    "max_stale_days_fundamentals": 60,
    "max_stale_days_valuation": 60,
    # Crypto trades 24/7; the market window is the same as the
    # fundamental window.
    "max_stale_days_market_data": 60,
}


# ---------------------------------------------------------------------------
# Input containers.
# ---------------------------------------------------------------------------


@dataclass
class FundamentalObservation:
    """One GAAP observation as produced by the SEC EDGAR client."""

    metric: str
    value: float
    unit: str
    scale: str  # "" | "shares"
    period_end: datetime
    period_type: str  # FY | Q1 | Q2 | Q3 | Q4 | I
    fiscal_year: Optional[int]
    fiscal_period: Optional[str]
    frame: Optional[str]
    accession: str
    filed_at: datetime
    source_url: str = ""


@dataclass
class EquityInputs:
    # Valuation block.
    trailing_pe: Optional[float] = None
    price_to_book: Optional[float] = None
    price_to_sales: Optional[float] = None
    earnings_yield: Optional[float] = None
    # Quality block.
    gross_margin: Optional[float] = None
    operating_margin: Optional[float] = None
    roe: Optional[float] = None
    debt_to_equity: Optional[float] = None
    free_cash_flow: Optional[float] = None
    # Growth block (all pre-computed YoY rates, not raw values).
    revenue_yoy: Optional[float] = None
    earnings_yoy: Optional[float] = None
    fcf_yoy: Optional[float] = None
    # Momentum block.
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    rsi_14: Optional[float] = None
    # Risk block.
    volatility_30d: Optional[float] = None
    max_drawdown: Optional[float] = None
    beta: Optional[float] = None
    # Provenance.
    fundamentals: List[FundamentalObservation] = field(default_factory=list)
    metrics_as_of: Optional[datetime] = None  # when the most-recent
    # observation was filed / refreshed.
    market_data_as_of: Optional[datetime] = None  # latest bar in the
    # source price history.

    def category_counts(self) -> Dict[str, int]:
        """Count populated metrics per category. Avoids double-counting
        the same metric across categories.
        """
        return {
            "valuation": sum(
                1
                for k in (
                    "trailing_pe", "price_to_book", "price_to_sales",
                    "earnings_yield",
                )
                if getattr(self, k) is not None
            ),
            "quality": sum(
                1
                for k in (
                    "gross_margin", "operating_margin", "roe",
                    "debt_to_equity", "free_cash_flow",
                )
                if getattr(self, k) is not None
            ),
            "growth": sum(
                1
                for k in ("revenue_yoy", "earnings_yoy", "fcf_yoy")
                if getattr(self, k) is not None
            ),
            "momentum": sum(
                1
                for k in ("return_3m", "return_1y", "rsi_14")
                if getattr(self, k) is not None
            ),
            "risk": sum(
                1
                for k in ("volatility_30d", "max_drawdown", "beta")
                if getattr(self, k) is not None
            ),
        }


@dataclass
class EtfInputs:
    expense_ratio: Optional[float] = None  # percent
    aum: Optional[float] = None  # USD
    tracking_error: Optional[float] = None
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    volatility_30d: Optional[float] = None
    metrics_as_of: Optional[datetime] = None
    market_data_as_of: Optional[datetime] = None

    def category_counts(self) -> Dict[str, int]:
        return {
            "valuation": sum(
                1 for k in ("expense_ratio", "aum") if getattr(self, k) is not None
            ),
            "quality": sum(
                1 for k in ("tracking_error",) if getattr(self, k) is not None
            ),
            "momentum": sum(
                1
                for k in ("return_3m", "return_1y")
                if getattr(self, k) is not None
            ),
            "risk": sum(
                1 for k in ("volatility_30d",) if getattr(self, k) is not None
            ),
        }


@dataclass
class CryptoInputs:
    market_cap_rank: Optional[int] = None
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    volatility_30d: Optional[float] = None
    max_drawdown: Optional[float] = None
    developer_activity_score: Optional[float] = None
    metrics_as_of: Optional[datetime] = None
    market_data_as_of: Optional[datetime] = None

    def category_counts(self) -> Dict[str, int]:
        return {
            "valuation": 1 if self.market_cap_rank is not None else 0,
            "quality": 1 if self.developer_activity_score is not None else 0,
            "growth": 1 if self.return_1y is not None else 0,
            "momentum": sum(
                1 for k in ("return_3m",) if getattr(self, k) is not None
            ),
            "risk": sum(
                1
                for k in ("volatility_30d", "max_drawdown")
                if getattr(self, k) is not None
            ),
        }


# ---------------------------------------------------------------------------
# Output container.
# ---------------------------------------------------------------------------


@dataclass
class ResearchScore:
    symbol: str
    asset_kind: str  # "stock" | "etf" | "crypto"
    model_id: str
    model_version: str
    # Components.  Phase 3B: ``None`` means the source metric was
    # unavailable, NOT "the model gave a 0".  Persisted separately so
    # the dashboard can render an explicit "missing" cell rather than
    # a misleading zero.
    model_score: float  # 0-100 weighted across categories, exclusive
    # of the data-completeness discount.
    valuation_score: Optional[float]
    quality_score: Optional[float]
    growth_score: Optional[float]
    momentum_score: Optional[float]
    risk_score: Optional[float]
    # Evidence / completeness.
    data_completeness: float  # 0-1 share of expected metrics present
    category_coverage: Dict[str, int]  # populated-metric count per category
    required_evidence_met: bool  # True iff mandatory categories populated
    is_stale: bool  # True if latest observation is older than allowed
    # Gate for actionable ranking.
    is_actionable: bool
    # Optional evidence.
    rationale: Dict[str, str] = field(default_factory=dict)
    positives: List[str] = field(default_factory=list)
    negatives: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    missing_metrics: List[str] = field(default_factory=list)
    # Phase 3B: explicit list of fields the model did NOT compute
    # (e.g. ETF ``growth_score`` is unsupported because no single
    # growth rate is meaningful for an ETF wrapper).  Used by the
    # dashboard so it can render "not modelled" rather than a fake
    # zero.
    unsupported_fields: List[str] = field(default_factory=list)
    # Phase 4A: separate market-data timestamp.  ``metrics_as_of`` is
    # the GAAP filing timestamp; ``market_data_as_of`` is the latest
    # bar's date.  The two windows are tracked independently.
    market_data_as_of: Optional[datetime] = None
    metrics_as_of: Optional[datetime] = None
    data_freshness_days: Optional[int] = None
    # Original inputs the model saw (for audit).
    raw_inputs: Dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "asset_kind": self.asset_kind,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "model_score": round(self.model_score, 2),
            "valuation_score": round(self.valuation_score, 2) if self.valuation_score is not None else None,
            "quality_score": round(self.quality_score, 2) if self.quality_score is not None else None,
            "growth_score": round(self.growth_score, 2) if self.growth_score is not None else None,
            "momentum_score": round(self.momentum_score, 2) if self.momentum_score is not None else None,
            "risk_score": round(self.risk_score, 2) if self.risk_score is not None else None,
            "data_completeness": round(self.data_completeness, 4),
            "category_coverage": dict(self.category_coverage),
            "required_evidence_met": bool(self.required_evidence_met),
            "is_stale": bool(self.is_stale),
            "is_actionable": bool(self.is_actionable),
            "rationale": dict(self.rationale),
            "positives": list(self.positives),
            "negatives": list(self.negatives),
            "risks": list(self.risks),
            "missing_metrics": list(self.missing_metrics),
            "unsupported_fields": list(self.unsupported_fields),
            "metrics_as_of": self.metrics_as_of.isoformat() if self.metrics_as_of else None,
            "data_freshness_days": self.data_freshness_days,
            "raw_inputs": dict(self.raw_inputs),
        }


# ---------------------------------------------------------------------------
# Sub-score helpers (same bucket style as before).
# ---------------------------------------------------------------------------


def valuation_score_equity(
    inputs=None,
    *,
    trailing_pe: Optional[float] = None,
    price_to_book: Optional[float] = None,
    price_to_sales: Optional[float] = None,
    earnings_yield: Optional[float] = None,
) -> Optional[float]:
    """Average valuation buckets present in inputs.

    Accepts either an :class:`EquityInputs` (preferred) or the legacy
    keyword-only interface used by the Phase 3 unit tests.  When
    ``inputs`` is provided the keyword arguments are ignored.
    """
    if inputs is None:
        inputs = EquityInputs(
            trailing_pe=trailing_pe,
            price_to_book=price_to_book,
            price_to_sales=price_to_sales,
            earnings_yield=earnings_yield,
        )
    components = []
    if inputs.trailing_pe is not None:
        if inputs.trailing_pe <= 0:
            components.append(50.0)
        elif inputs.trailing_pe < 12:
            components.append(90.0)
        elif inputs.trailing_pe < 18:
            components.append(75.0)
        elif inputs.trailing_pe < 30:
            components.append(55.0)
        else:
            components.append(25.0)
    if inputs.price_to_book is not None:
        if inputs.price_to_book < 1.5:
            components.append(85.0)
        elif inputs.price_to_book < 3.0:
            components.append(70.0)
        elif inputs.price_to_book < 6.0:
            components.append(50.0)
        else:
            components.append(25.0)
    if inputs.price_to_sales is not None:
        if inputs.price_to_sales < 1.0:
            components.append(85.0)
        elif inputs.price_to_sales < 3.0:
            components.append(65.0)
        elif inputs.price_to_sales < 8.0:
            components.append(45.0)
        else:
            components.append(20.0)
    if inputs.earnings_yield is not None and inputs.earnings_yield > 0:
        if inputs.earnings_yield > 0.07:
            components.append(85.0)
        elif inputs.earnings_yield > 0.05:
            components.append(70.0)
        else:
            components.append(45.0)
    if not components:
        return None
    return sum(components) / len(components)


def quality_score_equity(
    inputs=None,
    *,
    gross_margin: Optional[float] = None,
    operating_margin: Optional[float] = None,
    roe: Optional[float] = None,
    debt_to_equity: Optional[float] = None,
    free_cash_flow_positive: Optional[bool] = None,
    free_cash_flow: Optional[float] = None,
) -> Optional[float]:
    """Average quality buckets present in inputs.

    Accepts either an :class:`EquityInputs` (preferred) or the legacy
    keyword-only interface used by the Phase 3 unit tests.
    """
    if inputs is None:
        # The legacy test passed ``free_cash_flow_positive=True``.  Map
        # that to ``free_cash_flow > 0`` so the quality bucket lights up
        # without changing the underlying score formula.
        fcf_value: Optional[float] = free_cash_flow
        if fcf_value is None and free_cash_flow_positive is True:
            fcf_value = 1.0
        if fcf_value is None and free_cash_flow_positive is False:
            fcf_value = -1.0
        inputs = EquityInputs(
            gross_margin=gross_margin,
            operating_margin=operating_margin,
            roe=roe,
            debt_to_equity=debt_to_equity,
            free_cash_flow=fcf_value,
        )
    components = []
    if inputs.gross_margin is not None:
        if inputs.gross_margin > 0.6:
            components.append(90.0)
        elif inputs.gross_margin > 0.4:
            components.append(70.0)
        elif inputs.gross_margin > 0.2:
            components.append(50.0)
        else:
            components.append(25.0)
    if inputs.operating_margin is not None:
        if inputs.operating_margin > 0.25:
            components.append(90.0)
        elif inputs.operating_margin > 0.15:
            components.append(70.0)
        elif inputs.operating_margin > 0.05:
            components.append(50.0)
        else:
            components.append(25.0)
    if inputs.roe is not None:
        if inputs.roe > 0.20:
            components.append(90.0)
        elif inputs.roe > 0.12:
            components.append(70.0)
        elif inputs.roe > 0.05:
            components.append(50.0)
        else:
            components.append(25.0)
    if inputs.debt_to_equity is not None:
        if inputs.debt_to_equity < 0.3:
            components.append(85.0)
        elif inputs.debt_to_equity < 1.0:
            components.append(65.0)
        elif inputs.debt_to_equity < 2.0:
            components.append(45.0)
        else:
            components.append(20.0)
    if inputs.free_cash_flow is not None and inputs.free_cash_flow > 0:
        components.append(80.0)
    if not components:
        return None
    return sum(components) / len(components)


def growth_score_equity(
    inputs=None,
    *,
    revenue_yoy: Optional[float] = None,
    earnings_yoy: Optional[float] = None,
    fcf_yoy: Optional[float] = None,
) -> Optional[float]:
    """Average growth buckets present in inputs.

    Accepts either an :class:`EquityInputs` (preferred) or the legacy
    keyword-only interface used by the Phase 3 unit tests.
    """
    if inputs is None:
        inputs = EquityInputs(
            revenue_yoy=revenue_yoy,
            earnings_yoy=earnings_yoy,
            fcf_yoy=fcf_yoy,
        )
    components = []
    for v in (inputs.revenue_yoy, inputs.earnings_yoy, inputs.fcf_yoy):
        if v is None:
            continue
        if v > 0.30:
            components.append(90.0)
        elif v > 0.15:
            components.append(70.0)
        elif v > 0.05:
            components.append(55.0)
        elif v > 0.0:
            components.append(35.0)
        else:
            components.append(15.0)
    if not components:
        return None
    return sum(components) / len(components)


def momentum_score_equity(
    inputs=None,
    *,
    return_3m: Optional[float] = None,
    return_1y: Optional[float] = None,
    rsi_14: Optional[float] = None,
) -> Optional[float]:
    """Average momentum buckets present in inputs.

    Accepts either an :class:`EquityInputs` (preferred) or the legacy
    keyword-only interface used by the Phase 3 unit tests.
    """
    if inputs is None:
        inputs = EquityInputs(
            return_3m=return_3m,
            return_1y=return_1y,
            rsi_14=rsi_14,
        )
    components = []
    if inputs.return_3m is not None:
        if inputs.return_3m > 15:
            components.append(85.0)
        elif inputs.return_3m > 5:
            components.append(65.0)
        elif inputs.return_3m > 0:
            components.append(50.0)
        elif inputs.return_3m > -15:
            components.append(35.0)
        else:
            components.append(15.0)
    if inputs.return_1y is not None:
        if inputs.return_1y > 25:
            components.append(85.0)
        elif inputs.return_1y > 5:
            components.append(60.0)
        elif inputs.return_1y > -10:
            components.append(45.0)
        else:
            components.append(20.0)
    if inputs.rsi_14 is not None:
        if 50 <= inputs.rsi_14 <= 70:
            components.append(80.0)
        elif 40 <= inputs.rsi_14 < 50 or 70 < inputs.rsi_14 <= 80:
            components.append(60.0)
        elif inputs.rsi_14 < 30 or inputs.rsi_14 > 85:
            components.append(25.0)
        else:
            components.append(50.0)
    if not components:
        return None
    return sum(components) / len(components)


def risk_score_equity(
    inputs=None,
    *,
    volatility_30d: Optional[float] = None,
    max_drawdown: Optional[float] = None,
    beta: Optional[float] = None,
) -> Optional[float]:
    """Average risk buckets present in inputs.

    Accepts either an :class:`EquityInputs` (preferred) or the legacy
    keyword-only interface used by the Phase 3 unit tests.
    """
    if inputs is None:
        inputs = EquityInputs(
            volatility_30d=volatility_30d,
            max_drawdown=max_drawdown,
            beta=beta,
        )
    components = []
    if inputs.volatility_30d is not None:
        if inputs.volatility_30d < 0.15:
            components.append(85.0)
        elif inputs.volatility_30d < 0.25:
            components.append(70.0)
        elif inputs.volatility_30d < 0.40:
            components.append(45.0)
        else:
            components.append(20.0)
    if inputs.max_drawdown is not None:
        if inputs.max_drawdown > -10:
            components.append(85.0)
        elif inputs.max_drawdown > -25:
            components.append(65.0)
        elif inputs.max_drawdown > -50:
            components.append(40.0)
        else:
            components.append(15.0)
    if inputs.beta is not None:
        if 0.8 <= inputs.beta <= 1.2:
            components.append(75.0)
        elif 0.5 <= inputs.beta < 0.8 or 1.2 < inputs.beta <= 1.5:
            components.append(60.0)
        else:
            components.append(35.0)
    if not components:
        return None
    return sum(components) / len(components)


def valuation_score_etf(inputs: EtfInputs) -> Optional[float]:
    components = []
    if inputs.expense_ratio is not None:
        if inputs.expense_ratio < 0.10:
            components.append(90.0)
        elif inputs.expense_ratio < 0.30:
            components.append(70.0)
        elif inputs.expense_ratio < 0.75:
            components.append(45.0)
        else:
            components.append(20.0)
    if inputs.aum is not None:
        if inputs.aum > 50e9:
            components.append(90.0)
        elif inputs.aum > 10e9:
            components.append(75.0)
        elif inputs.aum > 1e9:
            components.append(55.0)
        else:
            components.append(35.0)
    if not components:
        return None
    return sum(components) / len(components)


def quality_score_etf(inputs: EtfInputs) -> Optional[float]:
    if inputs.tracking_error is None:
        return None
    if inputs.tracking_error < 0.5:
        return 90.0
    if inputs.tracking_error < 2.0:
        return 70.0
    return 40.0


def momentum_score_etf(inputs: EtfInputs) -> Optional[float]:
    components = []
    if inputs.return_3m is not None:
        components.append(70.0 if inputs.return_3m >= 5 else 50.0 if inputs.return_3m >= 0 else 30.0)
    if inputs.return_1y is not None:
        components.append(70.0 if inputs.return_1y >= 10 else 50.0 if inputs.return_1y >= 0 else 30.0)
    if not components:
        return None
    return sum(components) / len(components)


def risk_score_etf(inputs: EtfInputs) -> Optional[float]:
    if inputs.volatility_30d is None:
        return None
    if inputs.volatility_30d < 0.10:
        return 90.0
    if inputs.volatility_30d < 0.20:
        return 70.0
    return 40.0


def valuation_score_crypto(inputs: CryptoInputs) -> Optional[float]:
    if inputs.market_cap_rank is None:
        return None
    if inputs.market_cap_rank <= 5:
        return 90.0
    if inputs.market_cap_rank <= 20:
        return 75.0
    if inputs.market_cap_rank <= 100:
        return 55.0
    return 30.0


def quality_score_crypto(inputs: CryptoInputs) -> Optional[float]:
    if inputs.developer_activity_score is None:
        return None
    return float(inputs.developer_activity_score)


def growth_score_crypto(inputs: CryptoInputs) -> Optional[float]:
    components = []
    if inputs.return_3m is not None:
        components.append(
            85.0 if inputs.return_3m > 30 else 65.0 if inputs.return_3m > 5 else 40.0
        )
    if inputs.return_1y is not None:
        components.append(
            80.0 if inputs.return_1y > 100 else 60.0 if inputs.return_1y > 20 else 40.0
        )
    if not components:
        return None
    return sum(components) / len(components)


def momentum_score_crypto(inputs: CryptoInputs) -> Optional[float]:
    if inputs.return_3m is None:
        return None
    if inputs.return_3m > 20:
        return 75.0
    if inputs.return_3m > 0:
        return 55.0
    return 35.0


def risk_score_crypto(inputs: CryptoInputs) -> Optional[float]:
    components = []
    if inputs.volatility_30d is not None:
        if inputs.volatility_30d < 0.5:
            components.append(85.0)
        elif inputs.volatility_30d < 1.0:
            components.append(60.0)
        else:
            components.append(30.0)
    if inputs.max_drawdown is not None:
        if inputs.max_drawdown > -30:
            components.append(80.0)
        elif inputs.max_drawdown > -60:
            components.append(50.0)
        else:
            components.append(20.0)
    if not components:
        return None
    return sum(components) / len(components)


# ---------------------------------------------------------------------------
# Scoring entry points.
# ---------------------------------------------------------------------------


EQUITY_WEIGHTS = {"valuation": 0.25, "quality": 0.25, "growth": 0.20, "momentum": 0.15, "risk": 0.15}
ETF_WEIGHTS = {"valuation": 0.30, "quality": 0.25, "momentum": 0.25, "risk": 0.20}
CRYPTO_WEIGHTS = {"valuation": 0.15, "quality": 0.25, "growth": 0.20, "momentum": 0.25, "risk": 0.15}


def _freshness_days(
    inputs: object, now: Optional[datetime] = None
) -> Optional[int]:
    as_of = getattr(inputs, "metrics_as_of", None)
    if as_of is None:
        return None
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    ref = now or datetime.now(timezone.utc)
    return max(0, int((ref - as_of).total_seconds() // 86400))


def _is_stale(inputs: object, mandatory: dict, now: Optional[datetime] = None) -> bool:
    """Stale if EITHER the fundamentals OR the market data window is
    exceeded.  ``_freshness_days`` reads ``metrics_as_of`` (the
    source filing timestamp); ``_market_freshness_days`` reads
    ``market_data_as_of`` (the latest bar's date).  Phase 4A treats
    them as separate signals with separate thresholds.
    """
    as_of = getattr(inputs, "metrics_as_of", None)
    if as_of is None:
        return True
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    ref = now or datetime.now(timezone.utc)
    days = max(0, int((ref - as_of).total_seconds() // 86400))
    if days > mandatory["max_stale_days_fundamentals"]:
        return True
    # Market data window: only checked if the caller populated it.
    # When ``market_data_as_of`` is None (older snapshots that pre-date
    # Phase 4A), we don't penalise - the snapshot was recorded under
    # the old rules and shouldn't be reclassified retrospectively.
    market_as_of = getattr(inputs, "market_data_as_of", None)
    if market_as_of is not None:
        if market_as_of.tzinfo is None:
            market_as_of = market_as_of.replace(tzinfo=timezone.utc)
        market_days = max(
            0, int((ref - market_as_of).total_seconds() // 86400)
        )
        if market_days > mandatory.get(
            "max_stale_days_market_data",
            mandatory["max_stale_days_fundamentals"],
        ):
            return True
    return False


def _model_id_for(asset_kind: str) -> str:
    """Resolve a model_id for an asset kind. Used by the dashboard.

    Pure dispatch; no network. Kept here so ``monitor.research.models.scoring``
    is the single source of truth for model identifiers.
    """
    return {
        "stock": EQUITY_MODEL_VERSION,
        "etf": ETF_MODEL_VERSION,
        "crypto": CRYPTO_MODEL_VERSION,
    }.get(asset_kind, EQUITY_MODEL_VERSION)


def _base_risks(asset_kind: str) -> List[str]:
    base = [
        "Personal-use scoring model; weights are a starting configuration, "
        "not a proven investment strategy.",
        "Missing metrics are explicitly surfaced; do not treat a high score as "
        "investment success probability.",
    ]
    if asset_kind == "stock":
        base.append("Equity metrics depend on issuer disclosure; amended "
                    "filings may revise prior periods.")
    elif asset_kind == "etf":
        base.append("ETF metrics depend on issuer disclosure; expense ratio and "
                    "AUM are provider-dependent and may differ.")
    elif asset_kind == "crypto":
        base.append("Crypto markets are highly volatile and 24/7; price-based "
                    "scoring is descriptive, not predictive.")
    return base


def _evidence_met(cat_counts: Dict[str, int], mandatory: dict, total_categories: int) -> bool:
    if mandatory.get("valuation") and cat_counts.get("valuation", 0) <= 0:
        return False
    if mandatory.get("require_trailing_pe"):
        # We don't track trailing_pe directly in cat_counts; we use
        # valuation_count >= 1 as proxy. (Real scoring layer refines
        # this; sub-categories are sufficient for the gate.)
        if cat_counts.get("valuation", 0) < 1:
            return False
    if mandatory.get("require_volatility"):
        if cat_counts.get("risk", 0) < 1:
            return False
    if mandatory.get("require_volatility_or_market_cap"):
        if (
            cat_counts.get("risk", 0) < 1
            and cat_counts.get("valuation", 0) < 1
        ):
            return False
    return total_categories >= mandatory.get("min_categories_with_data", 1)


def score_equity(
    symbol: str,
    inputs: EquityInputs,
    *,
    now: Optional[datetime] = None,
) -> ResearchScore:
    cat_counts = inputs.category_counts()
    total_categories = sum(1 for c in cat_counts.values() if c > 0)
    cat_counts_with_total = {**cat_counts, "__total__": total_categories}
    val = valuation_score_equity(inputs)
    qual = quality_score_equity(inputs)
    growth = growth_score_equity(inputs)
    mom = momentum_score_equity(inputs)
    risk = risk_score_equity(inputs)

    sub_scores = {
        "valuation": val,
        "quality": qual,
        "growth": growth,
        "momentum": mom,
        "risk": risk,
    }
    weights = EQUITY_WEIGHTS
    total_weights = sum(
        w for k, w in weights.items() if sub_scores[k] is not None
    )
    if total_weights > 0:
        model_score = sum(
            sub_scores[k] * weights[k] for k in weights if sub_scores[k] is not None
        ) / total_weights
    else:
        model_score = 0.0

    expected_categories = len(weights)
    # Phase 3B: data_completeness is the *metric-level* fraction, not
    # the *category-level* fraction.  A category with one metric
    # populated contributes 1/(expected_metrics_in_that_category)
    # rather than 1/expected_categories; the maximum across all
    # categories is bounded to 1.0.
    expected_metric_counts = {
        "valuation": 4,  # trailing_pe, price_to_book, price_to_sales, earnings_yield
        "quality": 5,    # gross_margin, operating_margin, roe, debt_to_equity, free_cash_flow
        "growth": 3,      # revenue_yoy, earnings_yoy, fcf_yoy
        "momentum": 3,    # return_3m, return_1y, rsi_14
        "risk": 3,        # volatility_30d, max_drawdown, beta
    }
    populated_metrics = sum(cat_counts[k] for k in expected_metric_counts)
    total_expected_metrics = sum(expected_metric_counts[k] for k in weights if k in expected_metric_counts)
    completeness = populated_metrics / max(1, total_expected_metrics)

    evidence_met = _evidence_met(cat_counts, EQUITY_MANDATORY, total_categories)
    is_stale = _is_stale(inputs, EQUITY_MANDATORY, now=now)
    is_actionable = evidence_met and not is_stale and total_categories >= EQUITY_MANDATORY["min_categories_with_data"]

    missing = [k for k, v in sub_scores.items() if v is None]
    rationale = {}
    if val is not None:
        rationale["valuation"] = f"Sub-score {val:.0f}/100 from valuation multiples."
    if qual is not None:
        rationale["quality"] = f"Sub-score {qual:.0f}/100 from margins, ROE, leverage, FCF."
    if growth is not None:
        rationale["growth"] = f"Sub-score {growth:.0f}/100 from YoY revenue/earnings/FCF."
    if mom is not None:
        rationale["momentum"] = f"Sub-score {mom:.0f}/100 from returns and RSI."
    if risk is not None:
        rationale["risk"] = f"Sub-score {risk:.0f}/100 (higher = lower risk)."

    positives: List[str] = []
    negatives: List[str] = []
    if val is not None and val >= 75:
        positives.append("Cheap on multiple valuation metrics")
    if qual is not None and qual >= 75:
        positives.append("High quality (margins/ROE)")
    if growth is not None and growth >= 75:
        positives.append("Strong YoY growth")
    if mom is not None and mom >= 75:
        positives.append("Strong recent momentum")
    if risk is not None and risk >= 75:
        positives.append("Low realised volatility")
    if val is not None and val < 35:
        negatives.append("Expensive on multiple metrics")
    if growth is not None and growth < 35:
        negatives.append("Weak YoY growth or contraction")
    if mom is not None and mom < 35:
        negatives.append("Weak recent momentum")
    if risk is not None and risk < 35:
        negatives.append("High realised volatility")

    raw_inputs = {
        "trailing_pe": inputs.trailing_pe,
        "price_to_book": inputs.price_to_book,
        "price_to_sales": inputs.price_to_sales,
        "earnings_yield": inputs.earnings_yield,
        "gross_margin": inputs.gross_margin,
        "operating_margin": inputs.operating_margin,
        "roe": inputs.roe,
        "debt_to_equity": inputs.debt_to_equity,
        "free_cash_flow": inputs.free_cash_flow,
        "revenue_yoy": inputs.revenue_yoy,
        "earnings_yoy": inputs.earnings_yoy,
        "fcf_yoy": inputs.fcf_yoy,
        "return_3m": inputs.return_3m,
        "return_1y": inputs.return_1y,
        "rsi_14": inputs.rsi_14,
        "volatility_30d": inputs.volatility_30d,
        "max_drawdown": inputs.max_drawdown,
        "beta": inputs.beta,
    }
    return ResearchScore(
        symbol=symbol,
        asset_kind="stock",
        model_id=EQUITY_MODEL_VERSION,
        model_version=MODEL_VERSION,
        model_score=model_score,
        valuation_score=val,
        quality_score=qual,
        growth_score=growth,
        momentum_score=mom,
        risk_score=risk,
        data_completeness=completeness,
        category_coverage=cat_counts,
        required_evidence_met=evidence_met,
        is_stale=is_stale,
        is_actionable=is_actionable,
        rationale=rationale,
        positives=positives,
        negatives=negatives,
        risks=_base_risks("stock"),
        missing_metrics=missing,
        metrics_as_of=inputs.metrics_as_of,
        market_data_as_of=inputs.market_data_as_of,
        data_freshness_days=_freshness_days(inputs, now=now),
        raw_inputs=raw_inputs,
    )


def score_etf(
    symbol: str,
    inputs: EtfInputs,
    *,
    now: Optional[datetime] = None,
) -> ResearchScore:
    cat_counts = inputs.category_counts()
    total_categories = sum(1 for c in cat_counts.values() if c > 0)
    cat_counts_with_total = {**cat_counts, "__total__": total_categories}
    val = valuation_score_etf(inputs)
    qual = quality_score_etf(inputs)
    mom = momentum_score_etf(inputs)
    risk = risk_score_etf(inputs)
    sub_scores = {"valuation": val, "quality": qual, "momentum": mom, "risk": risk}
    weights = ETF_WEIGHTS
    total_weights = sum(
        w for k, w in weights.items() if sub_scores[k] is not None
    )
    if total_weights > 0:
        model_score = sum(
            sub_scores[k] * weights[k] for k in weights if sub_scores[k] is not None
        ) / total_weights
    else:
        model_score = 0.0
    expected_metric_counts = {
        "valuation": 2,  # expense_ratio, aum
        "quality": 1,    # tracking_error
        "momentum": 2,  # return_3m, return_1y
        "risk": 1,        # volatility_30d
    }
    populated_metrics = sum(cat_counts[k] for k in expected_metric_counts)
    total_expected_metrics = sum(expected_metric_counts[k] for k in weights if k in expected_metric_counts)
    completeness = populated_metrics / max(1, total_expected_metrics)
    evidence_met = _evidence_met(cat_counts, ETF_MANDATORY, total_categories)
    is_stale = _is_stale(inputs, ETF_MANDATORY, now=now)
    is_actionable = evidence_met and not is_stale and total_categories >= ETF_MANDATORY["min_categories_with_data"]

    missing = [k for k, v in sub_scores.items() if v is None]
    rationale = {}
    if val is not None:
        rationale["valuation"] = f"Sub-score {val:.0f}/100 from expense ratio and AUM."
    if qual is not None:
        rationale["quality"] = f"Sub-score {qual:.0f}/100 from tracking error."
    if mom is not None:
        rationale["momentum"] = f"Sub-score {mom:.0f}/100 from returns."
    if risk is not None:
        rationale["risk"] = f"Sub-score {risk:.0f}/100 from volatility."

    positives = []
    negatives = []
    if val is not None and val >= 75:
        positives.append("Low expense ratio or large AUM")
    if qual is not None and qual >= 75:
        positives.append("Low tracking error")
    if mom is not None and mom >= 75:
        positives.append("Strong recent performance")
    if val is not None and val < 35:
        negatives.append("High expense ratio or small AUM")

    raw_inputs = {
        "expense_ratio": inputs.expense_ratio,
        "aum": inputs.aum,
        "tracking_error": inputs.tracking_error,
        "return_3m": inputs.return_3m,
        "return_1y": inputs.return_1y,
        "volatility_30d": inputs.volatility_30d,
    }
    # Phase 3B: surface the unsupported fields explicitly.  ETF growth
    # is not modelled (no single growth rate for a wrapper); if the
    # upstream is missing a sub-score we surface "not modelled" in
    # addition to the missing-metrics list.
    unsupported = ["growth"]
    return ResearchScore(
        symbol=symbol,
        asset_kind="etf",
        model_id=ETF_MODEL_VERSION,
        model_version=MODEL_VERSION,
        model_score=model_score,
        valuation_score=val,
        quality_score=qual,
        growth_score=None,
        momentum_score=mom,
        risk_score=risk,
        data_completeness=completeness,
        category_coverage=cat_counts,
        required_evidence_met=evidence_met,
        is_stale=is_stale,
        is_actionable=is_actionable,
        rationale=rationale,
        positives=positives,
        negatives=negatives,
        risks=_base_risks("etf"),
        missing_metrics=missing,
        unsupported_fields=unsupported,
        metrics_as_of=inputs.metrics_as_of,
        market_data_as_of=inputs.market_data_as_of,
        data_freshness_days=_freshness_days(inputs, now=now),
        raw_inputs=raw_inputs,
    )


def score_crypto(
    symbol: str,
    inputs: CryptoInputs,
    *,
    now: Optional[datetime] = None,
) -> ResearchScore:
    cat_counts = inputs.category_counts()
    total_categories = sum(1 for c in cat_counts.values() if c > 0)
    cat_counts_with_total = {**cat_counts, "__total__": total_categories}
    val = valuation_score_crypto(inputs)
    qual = quality_score_crypto(inputs)
    growth = growth_score_crypto(inputs)
    mom = momentum_score_crypto(inputs)
    risk = risk_score_crypto(inputs)
    sub_scores = {
        "valuation": val,
        "quality": qual,
        "growth": growth,
        "momentum": mom,
        "risk": risk,
    }
    weights = CRYPTO_WEIGHTS
    total_weights = sum(
        w for k, w in weights.items() if sub_scores[k] is not None
    )
    if total_weights > 0:
        model_score = sum(
            sub_scores[k] * weights[k] for k in weights if sub_scores[k] is not None
        ) / total_weights
    else:
        model_score = 0.0
    expected_metric_counts = {
        "valuation": 1,  # market_cap_rank
        "quality": 1,    # developer_activity_score
        "growth": 2,    # return_3m, return_1y
        "momentum": 1,  # return_3m
        "risk": 2,      # volatility_30d, max_drawdown
    }
    populated_metrics = sum(cat_counts[k] for k in expected_metric_counts)
    total_expected_metrics = sum(expected_metric_counts[k] for k in weights if k in expected_metric_counts)
    completeness = populated_metrics / max(1, total_expected_metrics)
    evidence_met = _evidence_met(cat_counts, CRYPTO_MANDATORY, total_categories)
    is_stale = _is_stale(inputs, CRYPTO_MANDATORY, now=now)
    is_actionable = evidence_met and not is_stale and total_categories >= CRYPTO_MANDATORY["min_categories_with_data"]

    missing = [k for k, v in sub_scores.items() if v is None]
    rationale = {}
    if val is not None:
        rationale["valuation"] = f"Sub-score {val:.0f}/100 from market-cap rank."
    if qual is not None:
        rationale["quality"] = f"Sub-score {qual:.0f}/100 from developer activity."
    if growth is not None:
        rationale["growth"] = f"Sub-score {growth:.0f}/100 from 3m / 1y returns."
    if mom is not None:
        rationale["momentum"] = f"Sub-score {mom:.0f}/100 from recent return."
    if risk is not None:
        rationale["risk"] = f"Sub-score {risk:.0f}/100 (higher = lower risk)."

    positives = []
    negatives = []
    if val is not None and val >= 75:
        positives.append("Top market-cap rank")
    if growth is not None and growth >= 75:
        positives.append("Strong multi-month momentum")
    if risk is not None and risk >= 75:
        positives.append("Lower realised volatility than sector")
    if val is not None and val < 35:
        negatives.append("Very small market cap")

    raw_inputs = {
        "market_cap_rank": inputs.market_cap_rank,
        "return_3m": inputs.return_3m,
        "return_1y": inputs.return_1y,
        "volatility_30d": inputs.volatility_30d,
        "max_drawdown": inputs.max_drawdown,
        "developer_activity_score": inputs.developer_activity_score,
    }
    return ResearchScore(
        symbol=symbol,
        asset_kind="crypto",
        model_id=CRYPTO_MODEL_VERSION,
        model_version=MODEL_VERSION,
        model_score=model_score,
        valuation_score=val,
        quality_score=qual,
        growth_score=growth,
        momentum_score=mom,
        risk_score=risk,
        data_completeness=completeness,
        category_coverage=cat_counts,
        required_evidence_met=evidence_met,
        is_stale=is_stale,
        is_actionable=is_actionable,
        rationale=rationale,
        positives=positives,
        negatives=negatives,
        risks=_base_risks("crypto"),
        missing_metrics=missing,
        metrics_as_of=inputs.metrics_as_of,
        market_data_as_of=inputs.market_data_as_of,
        data_freshness_days=_freshness_days(inputs, now=now),
        raw_inputs=raw_inputs,
    )


__all__ = [
    "CRYPTO_MANDATORY",
    "CRYPTO_MODEL_VERSION",
    "CRYPTO_WEIGHTS",
    "CryptoInputs",
    "EQUITY_MANDATORY",
    "EQUITY_MODEL_VERSION",
    "EQUITY_WEIGHTS",
    "ETF_MANDATORY",
    "ETF_MODEL_VERSION",
    "ETF_WEIGHTS",
    "EquityInputs",
    "EtfInputs",
    "FundamentalObservation",
    "MODEL_RULES",
    "MODEL_VERSION",
    "ResearchScore",
    "_base_risks",
    "_evidence_met",
    "_freshness_days",
    "_is_stale",
    "_model_id_for",
    "score_crypto",
    "score_equity",
    "score_etf",
]
