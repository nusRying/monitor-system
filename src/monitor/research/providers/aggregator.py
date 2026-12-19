"""Aggregate raw SEC EDGAR periods into dashboard-ready metrics.

The provider returns one row per (concept, end_date). This module
normalises a list of fundamentals into the metric shape the dashboard
and the scoring engine expect. **We never invent metrics that are not
present in the underlying data.**
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from monitor.core.logging import get_logger
from monitor.research.providers.sec_edgar import (
    CONCEPT_REGISTRY,
    FundamentalPeriod,
    concept_for,
    metric_slug,
)

LOG = get_logger(__name__)


@dataclass
class AggregatedMetric:
    """The most recent observation of a single metric, plus prior-period context."""

    metric: str
    value: Optional[float]
    unit: str  # "USD", "USD/shares", "shares", "ratio", ...
    period_end: Optional[datetime]
    period_type: Optional[str]  # FY, Q1-Q4
    fiscal_year: Optional[int]
    source_url: str
    source_name: str
    filed_at: Optional[datetime]
    prior: Optional[float] = None  # value one period earlier, if any
    scale_hint: str = ""  # raw scale label from the unit (e.g. "USD")
    is_complete: bool = True

    def to_dict(self) -> dict:
        return {
            "metric": self.metric,
            "value": self.value,
            "unit": self.unit,
            "period_end": self.period_end.isoformat() if self.period_end else None,
            "period_type": self.period_type,
            "fiscal_year": self.fiscal_year,
            "source_url": self.source_url,
            "source_name": self.source_name,
            "filed_at": self.filed_at.isoformat() if self.filed_at else None,
            "prior": self.prior,
            "scale_hint": self.scale_hint,
            "is_complete": self.is_complete,
        }


def aggregate_latest(
    metric_periods: Dict[str, List[FundamentalPeriod]],
    *,
    source_url: str = "",
    source_name: str = "SEC EDGAR",
) -> Dict[str, AggregatedMetric]:
    """Take a ``{metric_key: [periods...]}`` map and produce dashboard-ready
    aggregations. The first element is the most recent observation;
    ``prior`` holds the previous one."""
    out: Dict[str, AggregatedMetric] = {}
    for metric, periods in metric_periods.items():
        sorted_periods = sorted(periods, key=lambda p: p.end, reverse=True)
        latest = sorted_periods[0] if sorted_periods else None
        prior = sorted_periods[1] if len(sorted_periods) > 1 else None
        if latest is None:
            out[metric] = AggregatedMetric(
                metric=metric,
                value=None,
                unit="",
                period_end=None,
                period_type=None,
                fiscal_year=None,
                source_url=source_url,
                source_name=source_name,
                filed_at=None,
                is_complete=False,
            )
            continue
        prior_value = prior.value if prior else None
        # Scale hint: derive from unit string when possible.
        scale_hint = latest.unit
        if isinstance(latest.value, float) and (math.isnan(latest.value) or not math.isfinite(latest.value)):
            latest_value: Optional[float] = None
        else:
            latest_value = latest.value
        out[metric] = AggregatedMetric(
            metric=metric,
            value=latest_value,
            unit=latest.unit,
            period_end=latest.end,
            period_type=latest.fiscal_period,
            fiscal_year=latest.fiscal_year,
            source_url=source_url,
            source_name=source_name,
            filed_at=latest.filed_at,
            prior=prior_value,
            scale_hint=scale_hint,
            is_complete=latest_value is not None,
        )
    return out


def fetch_metrics_for_ticker(
    ticker: str,
    *,
    sec_provider,
    metrics: Optional[Iterable[str]] = None,
    max_periods: int = 8,
) -> Dict[str, AggregatedMetric]:
    """High-level helper: fetch a set of concepts for a ticker."""
    metrics = list(metrics or CONCEPT_REGISTRY.keys())
    raw: Dict[str, List[FundamentalPeriod]] = {}
    for metric_key in metrics:
        concept = concept_for(metric_key)
        if concept is None:
            continue
        try:
            raw[metric_key] = sec_provider.fetch_concept(ticker, concept, max_periods=max_periods)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("sec.fetch.failed ticker=%s metric=%s err=%s", ticker, metric_key, exc)
            raw[metric_key] = []
    return aggregate_latest(raw)


__all__ = [
    "AggregatedMetric",
    "aggregate_latest",
    "fetch_metrics_for_ticker",
    "metric_slug",
]
