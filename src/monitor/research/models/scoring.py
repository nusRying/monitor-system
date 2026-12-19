"""Investment opportunity scoring models.

This module ships three independent scoring models - equities, ETFs,
and cryptocurrencies - because their risk profiles are not comparable.
Each model returns a :class:`ResearchScore` with both numeric
sub-scores and structured rationale, positives, negatives and risks.

All weights are documented as an **unvalidated starting configuration**
- changing them does not constitute investment advice.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Equity scoring (Phase 3 starting configuration).
#
# Weights are documented at the top of the file so consumers can audit
# them without reading the entire module. Sub-score scales are 0-100;
# the overall score is the weighted average of the four component scores
# plus a penalty for missing data.
# ---------------------------------------------------------------------------

EQUITY_WEIGHTS: Dict[str, float] = {
    "valuation": 25.0,
    "quality": 25.0,
    "growth": 20.0,
    "momentum": 15.0,
    "risk": 15.0,
}

EQUITY_MODEL_VERSION = "equity-v1"
ETF_MODEL_VERSION = "etf-v1"
CRYPTO_MODEL_VERSION = "crypto-v1"


@dataclass
class ResearchScore:
    """One symbol's research output."""

    symbol: str
    asset_kind: str  # "stock" | "etf" | "crypto"
    model_id: str
    overall_score: float
    valuation_score: float
    quality_score: float
    growth_score: float
    momentum_score: float
    risk_score: float
    data_completeness: float  # 0-1 fraction of metrics that were present
    rationale: Dict[str, str] = field(default_factory=dict)
    positives: List[str] = field(default_factory=list)
    negatives: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    is_complete: bool = True

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "asset_kind": self.asset_kind,
            "model_id": self.model_id,
            "overall_score": self.overall_score,
            "valuation_score": self.valuation_score,
            "quality_score": self.quality_score,
            "growth_score": self.growth_score,
            "momentum_score": self.momentum_score,
            "risk_score": self.risk_score,
            "data_completeness": self.data_completeness,
            "rationale": self.rationale,
            "positives": self.positives,
            "negatives": self.negatives,
            "risks": self.risks,
            "is_complete": self.is_complete,
        }


# ---------------------------------------------------------------------------
# Sub-score helpers. Each accepts ``None`` for missing data and returns
# ``None`` rather than guessing.
# ---------------------------------------------------------------------------


def valuation_score_equity(
    *,
    trailing_pe: Optional[float],
    price_to_book: Optional[float],
    price_to_sales: Optional[float],
    earnings_yield: Optional[float],
) -> Optional[float]:
    """Lower multiples are generally cheaper.

    Returns ``None`` when no multiple is present. We map each ratio
    into a 0-100 score using a coarse bucket table; we never claim the
    mapping is statistically calibrated.
    """
    components = []
    if trailing_pe is not None:
        if trailing_pe <= 0:
            components.append(50.0)  # earnings exception
        elif trailing_pe < 12:
            components.append(90.0)
        elif trailing_pe < 18:
            components.append(75.0)
        elif trailing_pe < 30:
            components.append(55.0)
        else:
            components.append(25.0)
    if price_to_book is not None:
        if price_to_book < 1.5:
            components.append(85.0)
        elif price_to_book < 3.0:
            components.append(70.0)
        elif price_to_book < 6.0:
            components.append(50.0)
        else:
            components.append(25.0)
    if price_to_sales is not None:
        if price_to_sales < 1.0:
            components.append(85.0)
        elif price_to_sales < 3.0:
            components.append(65.0)
        elif price_to_sales < 8.0:
            components.append(45.0)
        else:
            components.append(20.0)
    if earnings_yield is not None and earnings_yield > 0:
        # earnings_yield is 1/PE.
        if earnings_yield > 0.07:
            components.append(85.0)
        elif earnings_yield > 0.05:
            components.append(70.0)
        else:
            components.append(45.0)
    if not components:
        return None
    return sum(components) / len(components)


def quality_score_equity(
    *,
    gross_margin: Optional[float],
    operating_margin: Optional[float],
    roe: Optional[float],
    debt_to_equity: Optional[float],
    free_cash_flow_positive: Optional[bool],
) -> Optional[float]:
    components = []
    if gross_margin is not None:
        if gross_margin > 0.6:
            components.append(90.0)
        elif gross_margin > 0.4:
            components.append(70.0)
        elif gross_margin > 0.2:
            components.append(50.0)
        else:
            components.append(25.0)
    if operating_margin is not None:
        if operating_margin > 0.25:
            components.append(90.0)
        elif operating_margin > 0.15:
            components.append(70.0)
        elif operating_margin > 0.05:
            components.append(50.0)
        else:
            components.append(25.0)
    if roe is not None:
        if roe > 0.20:
            components.append(90.0)
        elif roe > 0.12:
            components.append(70.0)
        elif roe > 0.05:
            components.append(50.0)
        else:
            components.append(25.0)
    if debt_to_equity is not None:
        if debt_to_equity < 0.3:
            components.append(85.0)
        elif debt_to_equity < 1.0:
            components.append(65.0)
        elif debt_to_equity < 2.0:
            components.append(45.0)
        else:
            components.append(20.0)
    if free_cash_flow_positive is True:
        components.append(80.0)
    if not components:
        return None
    return sum(components) / len(components)


def growth_score_equity(
    *,
    revenue_yoy: Optional[float],
    earnings_yoy: Optional[float],
    fcf_yoy: Optional[float],
) -> Optional[float]:
    """Year-over-year growth rates. ``None`` if unknown."""
    components = []
    for v in (revenue_yoy, earnings_yoy, fcf_yoy):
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
    *,
    return_3m: Optional[float],
    return_1y: Optional[float],
    rsi_14: Optional[float],
) -> Optional[float]:
    components = []
    if return_3m is not None:
        if return_3m > 15:
            components.append(85.0)
        elif return_3m > 5:
            components.append(65.0)
        elif return_3m > 0:
            components.append(50.0)
        elif return_3m > -15:
            components.append(35.0)
        else:
            components.append(15.0)
    if return_1y is not None:
        if return_1y > 25:
            components.append(85.0)
        elif return_1y > 5:
            components.append(60.0)
        elif return_1y > -10:
            components.append(45.0)
        else:
            components.append(20.0)
    if rsi_14 is not None:
        if 50 <= rsi_14 <= 70:
            components.append(80.0)
        elif 40 <= rsi_14 < 50 or 70 < rsi_14 <= 80:
            components.append(60.0)
        elif rsi_14 < 30 or rsi_14 > 85:
            components.append(25.0)
        else:
            components.append(50.0)
    if not components:
        return None
    return sum(components) / len(components)


def risk_score_equity(
    *,
    volatility_30d: Optional[float],
    max_drawdown: Optional[float],
    beta: Optional[float],
) -> Optional[float]:
    """Higher score = lower risk. Returns ``None`` when no risk metric."""
    components = []
    if volatility_30d is not None:
        if volatility_30d < 0.15:
            components.append(85.0)
        elif volatility_30d < 0.25:
            components.append(70.0)
        elif volatility_30d < 0.40:
            components.append(45.0)
        else:
            components.append(20.0)
    if max_drawdown is not None:
        # max_drawdown is a negative percent (e.g. -25 means -25%).
        # Closer to 0 = better.
        if max_drawdown > -10:
            components.append(85.0)
        elif max_drawdown > -25:
            components.append(65.0)
        elif max_drawdown > -50:
            components.append(40.0)
        else:
            components.append(15.0)
    if beta is not None:
        if 0.8 <= beta <= 1.2:
            components.append(75.0)
        elif 0.5 <= beta < 0.8 or 1.2 < beta <= 1.5:
            components.append(60.0)
        else:
            components.append(35.0)
    if not components:
        return None
    return sum(components) / len(components)


# ---------------------------------------------------------------------------
# Equity scoring entry point.
# ---------------------------------------------------------------------------


@dataclass
class EquityInputs:
    trailing_pe: Optional[float] = None
    price_to_book: Optional[float] = None
    price_to_sales: Optional[float] = None
    earnings_yield: Optional[float] = None
    gross_margin: Optional[float] = None
    operating_margin: Optional[float] = None
    roe: Optional[float] = None
    debt_to_equity: Optional[float] = None
    free_cash_flow_positive: Optional[bool] = None
    revenue_yoy: Optional[float] = None
    earnings_yoy: Optional[float] = None
    fcf_yoy: Optional[float] = None
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    rsi_14: Optional[float] = None
    volatility_30d: Optional[float] = None
    max_drawdown: Optional[float] = None
    beta: Optional[float] = None


def score_equity(symbol: str, inputs: EquityInputs) -> ResearchScore:
    """Score a single equity. Sub-scores are 0-100 or ``None`` when the
    underlying metric is missing; ``overall_score`` is the weighted
    average of *available* sub-scores, scaled to the documented weights.
    Missing data reduces ``data_completeness`` and ``is_complete``."""
    val = valuation_score_equity(
        trailing_pe=inputs.trailing_pe,
        price_to_book=inputs.price_to_book,
        price_to_sales=inputs.price_to_sales,
        earnings_yield=inputs.earnings_yield,
    )
    qual = quality_score_equity(
        gross_margin=inputs.gross_margin,
        operating_margin=inputs.operating_margin,
        roe=inputs.roe,
        debt_to_equity=inputs.debt_to_equity,
        free_cash_flow_positive=inputs.free_cash_flow_positive,
    )
    growth = growth_score_equity(
        revenue_yoy=inputs.revenue_yoy,
        earnings_yoy=inputs.earnings_yoy,
        fcf_yoy=inputs.fcf_yoy,
    )
    mom = momentum_score_equity(
        return_3m=inputs.return_3m,
        return_1y=inputs.return_1y,
        rsi_14=inputs.rsi_14,
    )
    risk = risk_score_equity(
        volatility_30d=inputs.volatility_30d,
        max_drawdown=inputs.max_drawdown,
        beta=inputs.beta,
    )
    sub_scores = {
        "valuation": val,
        "quality": qual,
        "growth": growth,
        "momentum": mom,
        "risk": risk,
    }
    # Data completeness: fraction of sub-scores that were computable.
    present = sum(1 for v in sub_scores.values() if v is not None)
    completeness = present / len(sub_scores)
    # Weighted average using only available sub-scores, scaled to the
    # full weight range so a 0-100 sub-score still maps to the same
    # 0-100 overall scale.
    if present == 0:
        overall = 0.0
    else:
        weight_total = sum(EQUITY_WEIGHTS[k] for k, v in sub_scores.items() if v is not None)
        overall = (
            sum(sub_scores[k] * EQUITY_WEIGHTS[k] for k, v in sub_scores.items() if v is not None)
            / weight_total
        )

    positives: List[str] = []
    negatives: List[str] = []
    rationale: Dict[str, str] = {}
    if val is not None:
        rationale["valuation"] = f"Score {val:.0f}/100 from valuation multiples."
    if qual is not None:
        rationale["quality"] = f"Score {qual:.0f}/100 from margins, ROE, leverage."
    if growth is not None:
        rationale["growth"] = f"Score {growth:.0f}/100 from YoY revenue/earnings growth."
    if mom is not None:
        rationale["momentum"] = f"Score {mom:.0f}/100 from 3m / 1y returns and RSI."
    if risk is not None:
        rationale["risk"] = f"Score {risk:.0f}/100 (higher = lower risk)."

    if val is not None and val >= 75:
        positives.append("Cheap on multiple metrics")
    if qual is not None and qual >= 75:
        positives.append("High quality (margins, ROE)")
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

    return ResearchScore(
        symbol=symbol,
        asset_kind="stock",
        model_id=EQUITY_MODEL_VERSION,
        overall_score=overall,
        valuation_score=val if val is not None else 0.0,
        quality_score=qual if qual is not None else 0.0,
        growth_score=growth if growth is not None else 0.0,
        momentum_score=mom if mom is not None else 0.0,
        risk_score=risk if risk is not None else 0.0,
        data_completeness=completeness,
        rationale=rationale,
        positives=positives,
        negatives=negatives,
        risks=[
            "Personal-use scoring model: weights are a starting configuration, "
            "not a proven investment strategy.",
            "Missing metrics are explicitly scored as 0 - interpret low "
            "data_completeness as 'we don't know', not 'bad'.",
        ],
        is_complete=completeness >= 0.6,
    )


# ---------------------------------------------------------------------------
# ETF scoring (very simple - ETFs are wrappers, so we lean on category,
# AUM and tracking error). Returns ``None`` for missing metrics and
# surfaces that explicitly in ``is_complete``.
# ---------------------------------------------------------------------------


@dataclass
class EtfInputs:
    aum: Optional[float] = None  # assets under management in USD
    category: Optional[str] = None
    expense_ratio: Optional[float] = None  # percent
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    volatility_30d: Optional[float] = None
    tracking_error: Optional[float] = None


ETF_WEIGHTS: Dict[str, float] = {
    "valuation": 30.0,
    "quality": 25.0,
    "momentum": 25.0,
    "risk": 20.0,
}


def score_etf(symbol: str, inputs: EtfInputs) -> ResearchScore:
    val_components = []
    if inputs.expense_ratio is not None:
        if inputs.expense_ratio < 0.10:
            val_components.append(90.0)
        elif inputs.expense_ratio < 0.30:
            val_components.append(70.0)
        elif inputs.expense_ratio < 0.75:
            val_components.append(45.0)
        else:
            val_components.append(20.0)
    if inputs.aum is not None:
        if inputs.aum > 50e9:
            val_components.append(90.0)
        elif inputs.aum > 10e9:
            val_components.append(75.0)
        elif inputs.aum > 1e9:
            val_components.append(55.0)
        else:
            val_components.append(35.0)
    val = sum(val_components) / len(val_components) if val_components else None

    qual_components = []
    if inputs.tracking_error is not None:
        if inputs.tracking_error < 0.5:
            qual_components.append(90.0)
        elif inputs.tracking_error < 2.0:
            qual_components.append(70.0)
        else:
            qual_components.append(40.0)
    qual = sum(qual_components) / len(qual_components) if qual_components else None

    mom_components = []
    if inputs.return_3m is not None:
        mom_components.append(70.0 if inputs.return_3m >= 5 else 50.0 if inputs.return_3m >= 0 else 30.0)
    if inputs.return_1y is not None:
        mom_components.append(70.0 if inputs.return_1y >= 10 else 50.0 if inputs.return_1y >= 0 else 30.0)
    mom = sum(mom_components) / len(mom_components) if mom_components else None

    risk_components = []
    if inputs.volatility_30d is not None:
        if inputs.volatility_30d < 0.10:
            risk_components.append(90.0)
        elif inputs.volatility_30d < 0.20:
            risk_components.append(70.0)
        else:
            risk_components.append(40.0)
    risk = sum(risk_components) / len(risk_components) if risk_components else None

    sub_scores = {
        "valuation": val,
        "quality": qual,
        "momentum": mom,
        "risk": risk,
    }
    present = sum(1 for v in sub_scores.values() if v is not None)
    completeness = present / len(sub_scores)
    if present == 0:
        overall = 0.0
    else:
        weight_total = sum(ETF_WEIGHTS[k] for k, v in sub_scores.items() if v is not None)
        overall = (
            sum(sub_scores[k] * ETF_WEIGHTS[k] for k, v in sub_scores.items() if v is not None)
            / weight_total
        )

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

    return ResearchScore(
        symbol=symbol,
        asset_kind="etf",
        model_id=ETF_MODEL_VERSION,
        overall_score=overall,
        valuation_score=val if val is not None else 0.0,
        quality_score=qual if qual is not None else 0.0,
        growth_score=0.0,
        momentum_score=mom if mom is not None else 0.0,
        risk_score=risk if risk is not None else 0.0,
        data_completeness=completeness,
        rationale={
            k: f"Score {v:.0f}/100."
            for k, v in sub_scores.items()
            if v is not None
        },
        positives=positives,
        negatives=negatives,
        risks=[
            "ETF scoring is structural - it does not predict price direction.",
        ],
        is_complete=completeness >= 0.6,
    )


# ---------------------------------------------------------------------------
# Crypto scoring (very simple - mostly momentum + on-chain-friendly
# proxies; missing metrics are explicit).
# ---------------------------------------------------------------------------


@dataclass
class CryptoInputs:
    return_3m: Optional[float] = None
    return_1y: Optional[float] = None
    volatility_30d: Optional[float] = None
    max_drawdown: Optional[float] = None
    market_cap_rank: Optional[int] = None
    developer_activity_score: Optional[float] = None  # 0-100


CRYPTO_WEIGHTS: Dict[str, float] = {
    "valuation": 15.0,
    "quality": 25.0,
    "growth": 20.0,
    "momentum": 25.0,
    "risk": 15.0,
}


def score_crypto(symbol: str, inputs: CryptoInputs) -> ResearchScore:
    # We do not have a stable ``valuation`` metric for crypto; the
    # 15 % weight is redistributed to ``quality`` (network quality) so
    # the component weights always sum to 100.
    val_components = []
    if inputs.market_cap_rank is not None:
        if inputs.market_cap_rank <= 5:
            val_components.append(90.0)
        elif inputs.market_cap_rank <= 20:
            val_components.append(75.0)
        elif inputs.market_cap_rank <= 100:
            val_components.append(55.0)
        else:
            val_components.append(30.0)
    val = sum(val_components) / len(val_components) if val_components else None

    qual_components = []
    if inputs.developer_activity_score is not None:
        qual_components.append(inputs.developer_activity_score)
    qual = sum(qual_components) / len(qual_components) if qual_components else None

    growth_components = []
    if inputs.return_3m is not None:
        growth_components.append(
            85.0 if inputs.return_3m > 30 else 65.0 if inputs.return_3m > 5 else 40.0
        )
    if inputs.return_1y is not None:
        growth_components.append(
            80.0 if inputs.return_1y > 100 else 60.0 if inputs.return_1y > 20 else 40.0
        )
    growth = sum(growth_components) / len(growth_components) if growth_components else None

    mom_components = []
    if inputs.return_3m is not None:
        mom_components.append(75.0 if inputs.return_3m > 20 else 55.0 if inputs.return_3m > 0 else 35.0)
    mom = sum(mom_components) / len(mom_components) if mom_components else None

    risk_components = []
    if inputs.volatility_30d is not None:
        if inputs.volatility_30d < 0.5:
            risk_components.append(85.0)
        elif inputs.volatility_30d < 1.0:
            risk_components.append(60.0)
        else:
            risk_components.append(30.0)
    if inputs.max_drawdown is not None:
        if inputs.max_drawdown > -30:
            risk_components.append(80.0)
        elif inputs.max_drawdown > -60:
            risk_components.append(50.0)
        else:
            risk_components.append(20.0)
    risk = sum(risk_components) / len(risk_components) if risk_components else None

    sub_scores = {
        "valuation": val,
        "quality": qual,
        "growth": growth,
        "momentum": mom,
        "risk": risk,
    }
    present = sum(1 for v in sub_scores.values() if v is not None)
    completeness = present / len(sub_scores)
    if present == 0:
        overall = 0.0
    else:
        weight_total = sum(CRYPTO_WEIGHTS[k] for k, v in sub_scores.items() if v is not None)
        overall = (
            sum(sub_scores[k] * CRYPTO_WEIGHTS[k] for k, v in sub_scores.items() if v is not None)
            / weight_total
        )

    positives: List[str] = []
    negatives: List[str] = []
    if val is not None and val >= 75:
        positives.append("Top market-cap rank")
    if growth is not None and growth >= 75:
        positives.append("Strong multi-month momentum")
    if risk is not None and risk >= 75:
        positives.append("Lower realised volatility than sector")
    if val is not None and val < 35:
        negatives.append("Very small market cap")

    return ResearchScore(
        symbol=symbol,
        asset_kind="crypto",
        model_id=CRYPTO_MODEL_VERSION,
        overall_score=overall,
        valuation_score=val if val is not None else 0.0,
        quality_score=qual if qual is not None else 0.0,
        growth_score=growth if growth is not None else 0.0,
        momentum_score=mom if mom is not None else 0.0,
        risk_score=risk if risk is not None else 0.0,
        data_completeness=completeness,
        rationale={
            k: f"Score {v:.0f}/100."
            for k, v in sub_scores.items()
            if v is not None
        },
        positives=positives,
        negatives=negatives,
        risks=[
            "Crypto markets are highly volatile and 24/7 - price-based "
            "scoring is descriptive, not predictive.",
        ],
        is_complete=completeness >= 0.4,
    )


__all__ = [
    "CRYPTO_MODEL_VERSION",
    "CRYPTO_WEIGHTS",
    "EQUITY_MODEL_VERSION",
    "EQUITY_WEIGHTS",
    "ETF_MODEL_VERSION",
    "ETF_WEIGHTS",
    "CryptoInputs",
    "EquityInputs",
    "EtfInputs",
    "ResearchScore",
    "score_crypto",
    "score_equity",
    "score_etf",
]
